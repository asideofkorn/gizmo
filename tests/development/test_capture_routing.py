"""Core 0.5.0: media guidance on captures, clearer discovery for unsupported domains, and capture to
canonical recipe over MCP. All fixtures are synthetic."""
from functools import cached_property
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import gizmo_core

import json

from core import Core
import gateway
import fixtures

HERE = Path(gizmo_core.RUNTIME)
RECIPE_TEXT = ("Weeknight lentil soup\nServes 4\n1 cup red lentils\n1 can diced tomatoes\n"
               "Simmer the lentils with the tomatoes for 20 minutes.")


def revision(**changes):
    row = {"id": "r1", "name": "Weeknight lentil soup", "created_at": "2026-11-30T12:00:00Z",
           "yield": {"kind": "exact", "value": 4, "unit": "serving"},
           "requirements": [{"id": "lentils", "ingredient_ref": {"kind": "ingredient", "id": "red-lentil"},
                             "quantity": {"kind": "exact", "value": 1, "unit": "cup"},
                             "measurement_state": {"form": "dry", "portion": "whole"},
                             "operations": [{"kind": "measure"}], "optional": False,
                             "original_text": "1 cup red lentils", "interpretation": "confirmed",
                             "substitutions": []}],
           "instructions": [{"text": "Simmer the lentils with the tomatoes for 20 minutes.",
                             "uses": [{"requirement_id": "lentils"}]}],
           "provenance": ["Transcribed from a recipe card photo"]}
    row.update(changes)
    return row


INGREDIENT = {"id": "red-lentil", "name": "Red lentil", "aliases": [], "provenance": ["Recipe card"]}


class Base(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Capture routing")
        self.core = Core(self.root, writable=True, can_execute=True)

    @cached_property
    def yes(self):
        """The user's saved yes. Made before the first preview: a new handle would make a preview stale."""
        return fixtures.approval(self.core)

    def rev(self):
        return self.core.discover()["revision"]

    def capture_recipe(self, op="op-cap-1", **extra):
        args = dict(operation_id=op, title="Lentil soup card", input_type="recipe", content=RECIPE_TEXT,
                    coverage="full", author="Recipe card",
                    captured="2026-11-29", tags=["recipe"], expected_revision=self.rev())
        args.update(extra)
        return self.core.capture_input(**args)

    def propose(self, op, input_id, **arguments):
        args = {"recipe_id": "lentil-soup", "input_id": input_id, "revision": revision(),
                "ingredients": [INGREDIENT], "confirmed_at": "2026-11-30T12:05:00Z",
                "provenance": ["User confirmed the transcription"], **arguments}
        self.yes
        return self.core.propose_operation(op, "create_recipe", args, self.rev())


class MediaGuidanceTests(Base):
    def test_capture_records_media_that_was_not_kept(self):
        saved = self.capture_recipe(media_note="1 photo of a recipe card, transcribed; photo not stored")
        source = saved["result"]["source_id"]
        found = self.core.get_context(source, domain="inputs")["matches"][0]
        self.assertEqual(found["media_note"], "1 photo of a recipe card, transcribed; photo not stored")

    def test_descriptions_distinguish_transcription_from_original(self):
        text = gateway.DESCRIPTIONS["capture_input"].lower()
        self.assertIn("transcription", text)
        self.assertIn("rather than its original", text)
        self.assertIn("media_note", text)


class UnsupportedDomainTests(Base):
    def test_unsupported_domain_is_explained(self):
        found = self.core.discover(task="How much did I spend on groceries?", domain="finances")
        block = found["unsupported_domain"]
        self.assertEqual(block["requested"], "finances")
        self.assertIn("recipes", block["supported"])
        self.assertIn("capture_input", block["how_to_save"])
        self.assertIn("no finances domain", block["message"].lower())
        self.assertEqual(found["guidance"]["status"], "unsupported")

    def test_missing_domain_never_reads_as_missing_facts(self):
        self.capture_recipe(op="op-cap-maya", content="Had dinner with Maya. Her daughter Lily started kindergarten.",
                            input_type="observation", title="Dinner note")
        block = self.core.discover(task="What is Maya's daughter's name?", domain="people")["unsupported_domain"]
        self.assertIn("get_context", block["message"])
        self.assertNotIn("no people records", block["message"].lower())
        self.assertIn("search", block["message"].lower())

    def test_supported_and_cross_domain_requests_are_not_flagged(self):
        for domain in ("recipes", "all", None):
            self.assertNotIn("unsupported_domain", self.core.discover(domain=domain), domain)

    def test_provisional_domain_is_not_unsupported(self):
        saved = self.capture_recipe()
        self.core.capture_observation("op-obs-garden", "garden", "tomato bed", "Planted two rows.",
                                      [saved["result"]["source_id"]], self.rev())
        found = self.core.discover(domain="garden")
        self.assertNotIn("unsupported_domain", found)
        self.assertIn("garden", found["provisional_domains"])


class RecipeFromCaptureTests(Base):
    def test_discover_registers_the_recipe_operation(self):
        self.assertIn("create_recipe", self.core.discover()["registered_operations"]["recipes"])
        forms = self.core.discover(domain="recipes")["registered_operations"]
        self.assertIn("input_id", forms["recipes"]["create_recipe"]["required"])

    def test_create_recipe_from_capture(self):
        saved = self.capture_recipe()
        source = saved["result"]["source_id"]
        proposal = self.propose("op-prop-1", source)
        preview = proposal["result"]["preview"]
        self.assertEqual((preview["recipe_id"], preview["name"], preview["input_id"]),
                         ("lentil-soup", "Weeknight lentil soup", source))
        ids = lambda: [m["id"] for m in self.core.get_context("lentil soup", domain="recipes")["matches"]]
        self.assertNotIn("lentil-soup", ids())
        done = self.core.execute_operation("op-exec-1", "op-prop-1", proposal["revision"], True, **self.yes)
        again = self.core.execute_operation("op-exec-1", "op-prop-1", proposal["revision"], True, **self.yes)
        self.assertEqual(done, again)
        recipe = next(m for m in self.core.get_context("lentil soup", domain="recipes")["matches"]
                      if m["id"] == "lentil-soup")
        self.assertEqual(recipe["id"], "lentil-soup")
        self.assertEqual(recipe["source"]["original_text"], RECIPE_TEXT)
        self.assertEqual(recipe["source"]["captured_on"], "2026-11-29")
        log = subprocess.run(["git", "-C", str(self.root), "show", "refs/heads/gizmo-core-state:personal/recipes/recipes.json"],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn(f"input:{source}", log)

    def recipe_from_capture_dated(self, captured):
        saved = self.capture_recipe(captured=captured)
        proposal = self.propose("op-prop-dated", saved["result"]["source_id"])
        self.core.execute_operation("op-exec-dated", "op-prop-dated", proposal["revision"], True, **self.yes)
        return next(m for m in self.core.get_context("lentil soup", domain="recipes")["matches"]
                    if m["id"] == "lentil-soup")

    def test_undated_input_becomes_a_recipe_with_an_unknown_date(self):
        # Core asks for captured=null when the date is unknown; the recipe must not invent one.
        self.assertIsNone(self.recipe_from_capture_dated(None)["source"]["captured_on"])

    def test_a_recipe_source_must_still_state_its_date_or_null(self):
        import recipes
        base = {"kind": "authored", "original_text": "Fictional notes"}
        recipes.validate_source({**base, "captured_on": None})
        with self.assertRaisesRegex(ValueError, "captured_on"):
            recipes.validate_source(base)

    def test_timestamped_input_gives_the_recipe_its_date(self):
        recipe = self.recipe_from_capture_dated("2026-11-29T18:05:00-08:00")
        self.assertEqual(recipe["source"]["captured_on"], "2026-11-29")

    def attribute_feedback(self, person_id, *, with_record):
        """Give the existing soup a recorded rating from a fictional cook, as real catalogs have."""
        feedback = self.root / "personal/recipes/feedback.json"
        doc = json.loads(feedback.read_text())
        doc["records"].append({
            "id": "soup-rating", "status": "recorded", "reported_on": "2026-11-29",
            "original_text": "Loved it, five stars", "basis": "reported", "uncertainty": None,
            "person_ref": {"kind": "person", "id": person_id},
            "recipe_ref": {"kind": "recipe-revision", "id": "soup", "revision_id": "r1"},
            "provenance": ["synthetic rating"]})
        feedback.write_text(json.dumps(doc))
        if with_record:
            people = self.root / "personal/people"
            people.mkdir(parents=True, exist_ok=True)
            (people / f"{person_id}.json").write_text(json.dumps({"id": person_id, "name": "Test Cook"}))
        fixtures._commit(self.root, "Attribute synthetic feedback")
        self.core = Core(self.root, writable=True, can_execute=True)

    def test_attributed_cooking_history_does_not_block_new_recipes(self):
        self.attribute_feedback("ck-test-cook", with_record=True)
        source = self.capture_recipe()["result"]["source_id"]
        proposal = self.propose("op-prop-attr", source)
        self.assertEqual(proposal["result"]["preview"]["recipe_id"], "lentil-soup")
        self.core.execute_operation("op-exec-attr", "op-prop-attr", proposal["revision"], True, **self.yes)
        ids = [m["id"] for m in self.core.get_context("lentil soup", domain="recipes")["matches"]]
        self.assertIn("lentil-soup", ids)

    def test_attribution_without_a_person_record_is_still_refused(self):
        self.attribute_feedback("ck-test-cook", with_record=False)
        source = self.capture_recipe()["result"]["source_id"]
        with self.assertRaisesRegex(ValueError, "Unverified person ck-test-cook"):
            self.propose("op-prop-unverified", source)

    def test_unknown_or_withdrawn_inputs_are_refused(self):
        with self.assertRaisesRegex(ValueError, "captured input"):
            self.propose("op-prop-x", "input-" + "0" * 64)
        saved = self.capture_recipe(op="op-cap-2")
        source = saved["result"]["source_id"]
        self.core.withdraw_input("op-wd-1", source, "duplicate", self.rev())
        with self.assertRaisesRegex(ValueError, "withdrawn"):
            self.propose("op-prop-y", source)

    def test_existing_recipe_id_is_refused_before_execution(self):
        saved = self.capture_recipe()
        with self.assertRaisesRegex(ValueError, "existing recipe"):
            self.propose("op-prop-dup", saved["result"]["source_id"], recipe_id="soup")

    def test_execution_needs_confirmation(self):
        saved = self.capture_recipe()
        proposal = self.propose("op-prop-2", saved["result"]["source_id"])
        with self.assertRaises(PermissionError):
            self.core.execute_operation("op-exec-2", "op-prop-2", proposal["revision"], False, **self.yes)

    def test_unsupported_action_lists_every_registered_operation(self):
        with self.assertRaisesRegex(ValueError, "create_recipe"):
            self.core.propose_operation("op-bad", "teleport", {}, self.rev())

    def test_inventory_operations_still_work(self):
        self.yes
        proposal = self.core.propose_operation("op-move", "move", {
            "item_id": "cup", "event_id": "move-cup", "destination": {"kind": "storage", "id": "shelf-b"},
            "provenance": ["User confirmed"], "confirmed_at": "2026-11-30T12:00:00Z"}, self.rev())
        done = self.core.execute_operation("op-move-x", "op-move", proposal["revision"], True, **self.yes)
        self.assertEqual(done["result"]["outcome"]["location"], {"kind": "storage", "id": "shelf-b"})


if __name__ == "__main__":
    unittest.main()
