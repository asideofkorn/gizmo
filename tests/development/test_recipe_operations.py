"""Revising, rating and archiving catalog recipes over MCP-equivalent Core calls (fictional data only)."""
import json

import fixtures
from test_capture_routing import Base, INGREDIENT, revision


class RecipeOperationTests(Base):
    def setUp(self):
        super().setUp()
        people = self.root / "personal/people"  # a fictional verified person, before Core writes anything
        people.mkdir(parents=True, exist_ok=True)
        (people / "ck-test-cook.json").write_text(json.dumps({"id": "ck-test-cook", "name": "Test Cook"}))
        fixtures._commit(self.root, "Add a fictional person")
        from core import Core
        self.core = Core(self.root, writable=True, can_execute=True)
        source = self.capture_recipe()["result"]["source_id"]
        proposal = self.propose("op-create", source)
        self.core.execute_operation("op-create-x", "op-create", proposal["revision"], True)

    def run_op(self, op, action, arguments):
        proposal = self.core.propose_operation(op, action, arguments, self.rev())
        done = self.core.execute_operation(op + "-x", op, proposal["revision"], True)
        return proposal["result"]["preview"], done

    def recipe(self):
        return next(m for m in self.core.get_context("lentil soup", domain="recipes")["matches"] if m["id"] == "lentil-soup")

    def revised(self, **changes):
        row = revision(id="r2", created_at="2026-12-01T09:00:00Z", provenance=["Corrected from the card"])
        row["instructions"] = [{"text": "Simmer the lentils with the tomatoes for 25 minutes.",
                                "uses": [{"requirement_id": "lentils"}]}]
        row.update(changes)
        return row

    def test_revise_keeps_history_and_shows_what_changed(self):
        pasted = self.capture_recipe(op="op-cap-pasted", content="Lentil soup\nSimmer 25 minutes.")["result"]["source_id"]
        preview, _ = self.run_op("op-rev", "revise_recipe", {
            "recipe_id": "lentil-soup", "revision": self.revised(), "input_id": pasted,
            "correction_reason": "Use the simmer time from the user's pasted card",
            "confirmed_at": "2026-12-01T09:05:00Z", "provenance": ["User confirmed the change"]})
        self.assertEqual((preview["previous_revision_id"], preview["revision_id"]), ("r1", "r2"))
        self.assertEqual(preview["changes"]["instructions"], {"before": 1, "after": 1})
        current = self.recipe()
        self.assertEqual(current["revision_id"], "r2")
        self.assertIn("25 minutes", current["instructions"][0]["text"])

    def test_revise_rejects_source_change_and_reused_revision_id_together(self):
        bad = self.revised(id="r1", source={"kind": "authored", "original_text": "x", "captured_on": "2026-12-01"})
        with self.assertRaisesRegex(ValueError, r"Found 2 problems.*already used.*source can't change"):
            self.core.propose_operation("op-rev-bad", "revise_recipe", {
                "recipe_id": "lentil-soup", "revision": bad, "correction_reason": "x",
                "confirmed_at": "2026-12-01T09:05:00Z", "provenance": ["x"]}, self.rev())

    def test_preview_lists_every_problem_at_once_and_suggests_existing_ingredients(self):
        row = revision()
        row["requirements"][0]["quantity"]["unit"] = "handful"
        row["requirements"][0]["ingredient_ref"]["id"] = "lentil"
        row["instructions"][0]["uses"].append({"requirement_id": "ghost"})
        with self.assertRaises(ValueError) as caught:
            self.propose("op-many", self.capture_recipe(op="op-cap-many")["result"]["source_id"],
                         recipe_id="lentil-soup-2", revision=row, ingredients=[])
        message = str(caught.exception)
        self.assertIn("Found 3 problems", message)
        self.assertIn("'handful' is not supported", message)
        self.assertIn("existing matches: ['red-lentil']", message)
        self.assertIn("unknown requirement 'ghost'", message)

    def test_stick_is_a_supported_unit(self):
        row = revision(id="r1")
        row["requirements"][0].update(quantity={"kind": "exact", "value": 1, "unit": "stick"},
                                      original_text="1 stick butter")
        source = self.capture_recipe(op="op-cap-stick")["result"]["source_id"]
        preview = self.propose("op-stick", source, recipe_id="stick-soup", revision={**row, "name": "Stick soup"},
                               ingredients=[])["result"]["preview"]
        self.assertEqual(preview["recipe_id"], "stick-soup")

    def test_record_feedback_is_attributed_to_a_verified_person(self):
        args = {"recipe_id": "lentil-soup", "feedback_id": "lentil-soup-rating-1", "original_text": "(Great)",
                "reported_on": "2026-12-07", "confirmed_at": "2026-12-07T10:00:00Z", "provenance": ["Recipe doc rating"]}
        with self.assertRaisesRegex(ValueError, "Unverified person ck-nobody"):
            self.core.propose_operation("op-fb-bad", "record_feedback", {**args, "person_id": "ck-nobody"}, self.rev())
        preview, _ = self.run_op("op-fb", "record_feedback", {**args, "person_id": "ck-test-cook"})
        self.assertEqual((preview["revision_id"], preview["original_text"]), ("r1", "(Great)"))
        feedback = self.recipe()["feedback"]
        self.assertEqual([(f["original_text"], f["person_ref"]["id"]) for f in feedback], [("(Great)", "ck-test-cook")])

    def test_archive_retires_the_recipe(self):
        self.run_op("op-arch", "archive_recipe", {"recipe_id": "lentil-soup", "reason": "No longer makes it",
                                                  "confirmed_at": "2026-12-07T10:00:00Z", "provenance": ["User asked"]})
        ids = [m["id"] for m in self.core.get_context("lentil soup", domain="recipes")["matches"]]
        self.assertNotIn("lentil-soup", ids)
        with self.assertRaisesRegex(ValueError, "archived"):
            self.core.propose_operation("op-rev-archived", "revise_recipe", {
                "recipe_id": "lentil-soup", "revision": self.revised(), "correction_reason": "x",
                "confirmed_at": "2026-12-07T11:00:00Z", "provenance": ["x"]}, self.rev())

    def test_recipe_note_refusal_says_what_to_cite(self):
        note = self.capture_recipe(op="op-cap-note", content="Lentil soup needs more cumin.")["result"]["source_id"]
        observe = lambda op, subject, sources: self.core.capture_observation(
            op, "recipes", subject, "Needs more cumin next time.", sources, self.rev())
        with self.assertRaisesRegex(ValueError, r"lentil-soup@r1"):
            observe("op-obs-unpinned", "lentil-soup", [note])
        with self.assertRaisesRegex(ValueError, r"'Lentil soup' is not a catalog recipe ID.*get_context"):
            observe("op-obs-name", "Lentil soup", [note])
        saved = observe("op-obs-pinned", "lentil-soup", [note, "lentil-soup@r1"])
        self.assertEqual(saved["result"]["subject"], "lentil-soup")


if __name__ == "__main__":
    import unittest
    unittest.main()
