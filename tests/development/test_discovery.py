"""Regression tests for task guidance returned by the public discovery capability."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
from test_inventory_domain import seed_inventory
from test_store import workspace


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        seed_inventory(root)
        recipes = root / "personal/recipes"
        recipes.mkdir(parents=True)
        for table in ("recipes", "ingredients", "feedback", "cooking-instances"):
            (recipes / (table + ".json")).write_text('{"schema_version":1,"records":[]}')
        workspace(root)
        self.read = Core(root)
        self.write = Core(root, writable=True)
        self.execute = Core(root, writable=True, can_execute=True)

    def test_original_fields_and_optional_inputs(self):
        base = self.read.discover()
        self.assertEqual(base["contract_version"], 1)
        self.assertEqual(base["guidance"]["version"], 1)
        self.assertEqual(base["guidance"]["status"], "general")
        self.assertEqual(base["registered_operations"], {})
        self.assertEqual(self.read.discover(domain="recipes")["guidance"]["domains"], ["recipes"])

    def test_distinguish_three_recipe_intents(self):
        for task, tool in (("capture this recipe from a link", "capture_input"),
                           ("I used less oil in this recipe today", "capture_observation"),
                           ("I decided to use less oil in this recipe from now on", "record_decision")):
            with self.subTest(task=task):
                guidance = self.write.discover(task=task)["guidance"]
                self.assertEqual(guidance["status"], "matched")
                self.assertEqual(guidance["domains"], ["recipes"])
                expected = (["get_context", "get_capture_skill", "find_input_captures", tool, "get_capture_receipt"]
                            if tool == "capture_input" else ["get_context", tool])
                self.assertEqual(guidance["suggested_tools"], expected)
                self.assertIn("personal/recipes/AGENTS.md", guidance["references"])

    def test_input_capture_and_read_intent(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace(root)
            result = Core(root, writable=True).discover("save this exactly")["guidance"]
            self.assertEqual(result["domains"], ["inputs"])
            self.assertIn("capture_input", result["suggested_tools"])

        mixed = self.write.discover("I added salt tonight and decided to add it from now on")["guidance"]
        self.assertEqual(mixed["status"], "ambiguous")
        self.assertEqual(mixed["suggested_tools"], ["get_context"])
        for task, expected in (("save this exactly", "capture_input"),
                               ("save this recipe exactly as I sent it", "capture_input"),
                               ("I added salt tonight", "capture_observation"),
                               ("use less oil from now on", "record_decision")):
            with self.subTest(task=task):
                g = self.write.discover(task)["guidance"]
                self.assertIn(expected, g["suggested_tools"])
                if expected == "capture_input":
                    self.assertIn("skills/capture/SKILL.md", g["references"])
                    self.assertTrue(any(step.startswith("Copy the source's own words exactly") for step in g["steps"]))
                    self.assertIn("get_capture_skill", g["suggested_tools"])
        self.assertEqual(self.write.discover("Find the recipe from this URL")["guidance"]["suggested_tools"],
                         ["get_context"])
        raw = self.write.discover("Capture an observation verbatim for later review", "inputs")
        self.assertIn("capture_input", raw["guidance"]["suggested_tools"])
        self.assertIn("inputs", raw["guidance"]["domains"])
        read = self.write.discover("What did I decide to use in this recipe from now on?")
        self.assertEqual(read["guidance"]["suggested_tools"], ["get_context"])

    def test_recipe_write_guidance_explains_reference_fields(self):
        guide = self.write.discover("I added salt tonight")["guidance"]
        instructions = " ".join(guide["steps"])
        self.assertIn("subject=recipe_id", instructions)
        self.assertIn('sources=["recipe_id@revision_id"]', instructions)

    def test_negated_write_and_polite_lookup_are_read_only(self):
        for task in ("Don't save this recipe exactly yet.", "Please show the recipe I used tonight."):
            with self.subTest(task=task):
                guidance = self.write.discover(task)["guidance"]
                self.assertEqual(guidance["suggested_tools"], ["get_context"])

    def test_inventory_permissions_and_read_only(self):
        task = "move an inventory item to a different shelf"
        for core, expected in ((self.read, ["get_context"]),
                               (self.write, ["get_context", "propose_operation"]),
                               (self.execute, ["get_context", "propose_operation", "execute_operation"])):
            with self.subTest(expected=expected):
                result = core.discover(task)
                guide = result["guidance"]
                self.assertEqual(guide["suggested_tools"], expected)
                self.assertIn("personal/inventory/AGENTS.md", guide["references"])
                self.assertTrue(set(guide["suggested_tools"]) <= set(result["capabilities"]))

    def test_unknown_ambiguous_and_unsupported_requests_get_safe_fallback(self):
        for task, domain, expected in (
                ("launch a satellite", None, "unknown"),
                ("compare my inventory with a recipe", None, "ambiguous"),
                ("move the inventory item", "unregistered", "unsupported"),
                ("delete the whole recipe database", "recipes", "matched")):
            with self.subTest(task=task):
                guide = self.execute.discover(task, domain)["guidance"]
                self.assertEqual(guide["status"], expected)
                self.assertEqual(guide["suggested_tools"], ["get_context"])

