"""Correcting entity handles: rename, names, keys, retire and restore. All names are fictional."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import fixtures
from core import Core


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True).stdout.decode()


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
            operation_id="op-note", title="Errands", input_type="observation", coverage="full", author="User",
            content="The parcel locker on Elm St is next to the grocer, not inside it.", captured="2026-12-01",
            tags=["places"], expected_revision=self.rev())["result"]["source_id"]
        self.grocer = self.entity("op-grocer", "Fixture Grocer Elm St", kind="place")
        self.wrong = self.entity("op-wrong", "Parcel Locker at Fixture Grocer", kind="place",
                                 aliases=["Locker inside the grocer"], keys=["phone:5105550100"])

    def rev(self):
        return self.core.discover()["revision"]

    def entity(self, op, label, **extra):
        return self.core.capture_entity(operation_id=op, label=label, sources=[self.note],
                                        expected_revision=self.rev(), **extra)["result"]["entity_id"]

    def correct(self, op, entity_id, **changes):
        return self.core.correct_entity(operation_id=op, entity_id=entity_id, expected_revision=self.rev(),
                                        reason=changes.pop("reason", "the user said it is wrong"), **changes)

    def found(self, query):
        return [c["entity_id"] for c in self.core.resolve_entity(query)["candidates"]]


class RenameTests(Base):
    def test_rename_keeps_the_id_and_the_reason(self):
        out = self.correct("op-c1", self.wrong, label="Parcel Locker, Elm St", reason="It is next to the grocer.")
        result = out["result"]
        self.assertEqual((result["entity_id"], result["label"]), (self.wrong, "Parcel Locker, Elm St"))
        self.assertEqual(result["changes"]["label"]["from"], "Parcel Locker at Fixture Grocer")
        self.assertEqual(self.found("Parcel Locker, Elm St"), [self.wrong])
        self.assertNotIn(self.wrong, self.found("Parcel Locker at Fixture Grocer"))
        view = self.core.get_context(self.wrong, domain="entities")["matches"][0]
        self.assertEqual(view["label"], "Parcel Locker, Elm St")
        # A retry with the same operation ID has one effect.
        again = self.core.correct_entity(operation_id="op-c1", entity_id=self.wrong, expected_revision=self.rev(),
                                         reason="It is next to the grocer.", label="Parcel Locker, Elm St")
        self.assertEqual(again["result"], result)

    def test_names_and_keys_can_be_removed_and_added_back(self):
        result = self.correct("op-c2", self.wrong, remove_aliases=["Locker inside the grocer"],
                              add_aliases=["Elm St locker"], remove_keys=["phone:(510) 555-0100"])["result"]
        self.assertEqual(result["aliases"], ["Elm St locker"])
        self.assertEqual(result["keys"], [])
        self.assertEqual(self.found("Locker inside the grocer"), [])
        self.assertEqual(self.found("5105550100"), [])
        self.assertEqual(self.found("Elm St locker"), [self.wrong])
        back = self.correct("op-c3", self.wrong, add_keys=["phone:5105550100"],
                            add_aliases=["Locker inside the grocer"])["result"]
        self.assertEqual(back["keys"], ["phone:5105550100"])
        self.assertIn("Locker inside the grocer", back["aliases"])

    def test_a_merged_handles_wrong_names_can_be_removed(self):
        right = self.entity("op-right", "Parcel Locker, Elm St", kind="place", distinct_from=[self.wrong])
        yes = fixtures.approval(self.core)
        self.core.confirm_identity(operation_id="op-merge", expected_revision=self.rev(), basis="the user said so",
                                   answers=[{"entity_id": right, "other_id": self.wrong, "answer": "same"}],
                                   **yes)
        merged = self.core.get_context(right, domain="entities")["matches"][0]
        self.assertIn("Parcel Locker at Fixture Grocer", merged["aliases"])
        # The old ID stands for the merged handle, so either ID can be corrected.
        result = self.correct("op-c4", self.wrong, remove_aliases=["Parcel Locker at Fixture Grocer",
                                                                   "locker inside the grocer"])["result"]
        self.assertEqual(result["entity_id"], right)
        self.assertEqual(result["aliases"], [])
        self.assertEqual(result["keys"], ["phone:5105550100"])
        self.assertEqual(self.found("Parcel Locker at Fixture Grocer"), [])
        self.assertEqual(self.found("Parcel Locker, Elm St"), [right])

    def test_refusals_say_what_to_do(self):
        cases = [({"remove_aliases": ["Parcel Locker at Fixture Grocer"]}, "is the label"),
                 ({"remove_aliases": ["Somewhere else"]}, "Its names are"),
                 ({"remove_keys": ["email:x@example.invalid"]}, "not a key"),
                 ({}, "Nothing to change"),
                 ({"label": "  "}, "nonempty"),
                 ({"status": "deleted"}, "active"),
                 ({"add_aliases": "one name"}, "list of nonempty strings")]
        for number, (changes, message) in enumerate(cases):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                self.correct(f"op-bad-{number}", self.wrong, **changes)
        with self.assertRaisesRegex(ValueError, "Unknown entity"):
            self.correct("op-bad-x", "ent-0000000000000000", label="X")
        with self.assertRaises(PermissionError):
            Core(self.root).correct_entity(operation_id="op-ro", entity_id=self.wrong, reason="r",
                                           expected_revision=self.rev(), label="X")


class RetireTests(Base):
    def setUp(self):
        super().setUp()
        self.core.capture_observation(
            operation_id="op-obs", domain="places", subject="Locker", text="The locker is inside the grocer.",
            sources=[self.note], entities=[self.wrong],
            relations=[{"from": self.wrong, "type": "located in", "to": self.grocer}], expected_revision=self.rev())

    def test_retire_hides_the_handle_lists_linked_records_and_restores(self):
        yes = fixtures.approval(self.core)
        result = self.correct("op-r1", self.wrong, status="retired", reason="Created by mistake.")["result"]
        self.assertEqual(result["status"], "retired")
        self.assertEqual(result["linked_records"], ["op-obs"])
        self.assertEqual(self.found("Parcel Locker"), [])
        self.assertEqual(self.found("5105550100"), [])
        grocer = self.core.get_context(self.grocer, domain="entities")["matches"][0]
        self.assertEqual(grocer["related"], [])
        with self.assertRaisesRegex(ValueError, "was retired \\(Created by mistake.\\)"):
            self.core.capture_observation(operation_id="op-obs2", domain="places", subject="Locker", text="x",
                                          sources=[self.note], entities=[self.wrong], expected_revision=self.rev())
        with self.assertRaisesRegex(ValueError, "was retired"):
            self.correct("op-r2", self.wrong, label="Something")
        with self.assertRaisesRegex(ValueError, "was retired"):
            self.core.confirm_identity(operation_id="op-merge", **yes, expected_revision=self.rev(),
                                       answers=[{"entity_id": self.grocer, "other_id": self.wrong, "answer": "same"}])
        restored = self.correct("op-r3", self.wrong, status="active", label="Parcel Locker, Elm St")["result"]
        self.assertEqual((restored["status"], restored["label"]), ("active", "Parcel Locker, Elm St"))
        self.assertEqual(self.found("Parcel Locker, Elm St"), [self.wrong])

    def test_a_flag_pointing_at_a_retired_handle_is_hidden(self):
        twin = self.entity("op-twin", "Parcel Locker at Fixture Grocer", kind="place")
        flags = self.core.resolve_entity("Parcel Locker at Fixture Grocer")["candidates"]
        self.assertTrue(any(p["entity_id"] == self.wrong for c in flags if c["entity_id"] == twin
                            for p in c["possible_same_as"]))
        self.correct("op-r4", self.wrong, status="retired")
        self.assertEqual(self.core.resolve_entity("Parcel Locker at Fixture Grocer")["candidates"][0]
                         ["possible_same_as"], [])
        self.assertEqual(self.core.identity_questions(status="all", entity_id=twin)["total"], 0)

    def test_withdraw_record_points_entities_to_correct_entity(self):
        with self.assertRaisesRegex(ValueError, "correct_entity"):
            self.core.withdraw_record(operation_id="op-w", record_id=self.wrong, reason="wrong place",
                                      expected_revision=self.rev())


class EntityAsSourceTests(Base):
    def test_an_entity_cited_as_a_source_points_to_its_own_sources(self):
        with self.assertRaisesRegex(ValueError, f"{self.wrong}.* entity handle.*{self.note}"):
            self.core.record_decision(operation_id="op-d", domain="places", subject="Locker",
                                      text="Use the locker next to the grocer.", sources=[self.wrong],
                                      decided_by="User", expected_revision=self.rev())
        with self.assertRaisesRegex(ValueError, "entities"):
            self.core.capture_observation(operation_id="op-o", domain="places", subject="Locker",
                                          text="The locker is by the grocer.", sources=[self.note, self.grocer],
                                          expected_revision=self.rev())


if __name__ == "__main__":
    unittest.main()
