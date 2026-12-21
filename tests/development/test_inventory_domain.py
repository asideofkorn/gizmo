"""Inventory adapter contracts using authored disposable canonical tables."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import inventory_domain as domain
import inventory as rules


def seed_inventory(root):
    folder = root / "personal/inventory"
    folder.mkdir(parents=True, exist_ok=True)
    if not (root / "AGENTS.md").exists():
        (root / "AGENTS.md").write_text("Use personal/inventory/AGENTS.md for inventory.\n")
    item = dict(id="cup", name="Blue cup", category="kitchen", description="", aliases=[],
                container=False, lifecycle="active", ownership={"kind": "unknown"},
                location={"kind": "storage", "id": "shelf-a"}, last_confirmed=None,
                provenance=["fixture"])
    records = {"items": [item], "tasks": [], "loans": [],
               "locations": [dict(id=key, kind="storage", name=key, aliases=[])
                             for key in ("shelf-a", "shelf-b")]}
    for table, rows in records.items():
        (folder / f"{table}.json").write_text(json.dumps({"schema_version": 1, "records": rows}))
    (folder / "movements.jsonl").write_bytes(b"")


def move_args():
    return dict(item_id="cup", event_id="move-cup", destination={"kind": "storage", "id": "shelf-b"},
                confirmed_at="2026-11-29T12:00:00Z", provenance=["fixture: saw cup moved"])


def correct_args():
    return dict(item_id="cup", correction_id="correct-cup", movement_id="move-cup",
                destination={"kind": "storage", "id": "shelf-a"},
                confirmed_at="2026-11-29T13:00:00Z", provenance=["fixture: observed cup on A"])


class Files:
    def __init__(self, root):
        self.files = {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def paths(self, prefix):
        return [path for path in self.files if path.startswith(prefix)]

    def read_bytes(self, path):
        return self.files[path]

    def write_bytes(self, path, value):
        self.files[path] = value


class InventoryContract(unittest.TestCase):
    def setUp(self):
        with TemporaryDirectory() as directory:
            seed_inventory(Path(directory))
            self.state = Files(Path(directory))

    def test_preview_move_correct_and_preserve_original_event(self):
        before = self.state.files.copy()
        receipt = domain.preview(self.state, "r1", "move", move_args())
        self.assertEqual(before, self.state.files)
        self.assertEqual(receipt["location"]["id"], "shelf-b")
        domain.apply_operation(self.state, "r1", "move", move_args())
        movement = self.state.files["personal/inventory/movements.jsonl"]
        domain.apply_operation(self.state, "r2", "correct", correct_args())
        row, = domain.search(self.state, "r3", "blue cup")
        self.assertEqual(row["effective_location"]["id"], "shelf-a")
        self.assertEqual(row["revision"], "r3")
        self.assertEqual(row["movements"], [])
        self.assertEqual(row["corrections"][0]["movement_id"], "move-cup")
        self.assertEqual(movement, self.state.files["personal/inventory/movements.jsonl"])

    def test_invalid_latest_correction_is_atomic(self):
        domain.apply_operation(self.state, "r1", "move", move_args())
        before = self.state.files.copy()
        args = correct_args()
        del args["destination"]
        with self.assertRaisesRegex(ValueError, "corrected placement"):
            domain.apply_operation(self.state, "r2", "correct", args)
        self.assertEqual(before, self.state.files)

    def test_forms_come_from_the_rules_and_their_examples_fit(self):
        self.assertEqual(set(domain.ACTIONS), set(rules.OPERATIONS))
        for action in ("capture", "reconcile", "dismiss", "add", "move", "correct", "dispose",
                       "plan", "complete", "cancel", "lend", "return"):
            self.assertIn(action, domain.ACTIONS)
            form = domain.OPERATION_FORMS[action]
            self.assertTrue(form["notes"], action)
            rules.check_form(action, form["example"])

    def test_rules_reject_arguments_outside_the_form(self):
        with self.assertRaisesRegex(ValueError, "unexpected \\['colour'\\]"):
            domain.preview(self.state, "r1", "move", {**move_args(), "colour": "blue"})
        args = move_args()
        del args["event_id"]
        with self.assertRaisesRegex(ValueError, "missing \\['event_id'\\]"):
            domain.preview(self.state, "r1", "move", args)
        with self.assertRaisesRegex(ValueError, "Inventory operations: capture"):
            domain.preview(self.state, "r1", "teleport", {})

    def test_capture_then_reconcile_into_a_new_item(self):
        observation = {"id": "obs-box", "kind": "observation", "raw": "The heater box is at home on shelf A",
                       "captured_at": "2026-12-11T15:00:00-08:00"}
        receipt = domain.preview(self.state, "r1", "capture", {"observation": observation,
                                                                  "provenance": ["fixture: user said"]})
        self.assertEqual(receipt["record_id"], "obs-box")
        self.assertNotIn("personal/inventory/observations.json", self.state.files)
        domain.apply_operation(self.state, "r1", "capture", {"observation": observation,
                                                              "provenance": ["fixture: user said"]})
        found, = domain.search(self.state, "r2", "heater box")
        self.assertEqual((found["kind"], found["source_id"]), ("pending_observation", "obs-box"))
        box = dict(id="heater-box", name="Heater box", aliases=[], category="packaging", description="",
                   container=True, lifecycle="active", ownership={"kind": "unknown"},
                   location={"kind": "storage", "id": "shelf-a"}, last_confirmed="2026-12-11")
        reconcile = {"observation_id": "obs-box", "item": box, "confirmed_at": "2026-12-11T15:05:00-08:00",
                     "provenance": ["fixture: user confirmed it is new"]}
        with self.assertRaisesRegex(ValueError, "Confirm new item"):
            domain.preview(self.state, "r2", "reconcile", reconcile)
        receipt = domain.apply_operation(self.state, "r2", "reconcile", {**reconcile, "confirmed_new": True})
        self.assertEqual(receipt["source_id"], "heater-box")
        self.assertEqual(receipt["changes"], {"items": {"added": ["heater-box"]},
                                              "observations": {"updated": ["obs-box"]}})
        row, = domain.search(self.state, "r3", "heater box")
        self.assertEqual(row["effective_location"]["id"], "shelf-a")
        stored = json.loads(self.state.files["personal/inventory/observations.json"])["records"]
        self.assertEqual((stored[0]["status"], stored[0]["item_id"]), ("resolved", "heater-box"))

    def test_add_checks_duplicates_and_dismiss_closes_an_observation(self):
        cup = dict(id="cup-2", name="Blue cup", aliases=[], category="kitchen", description="",
                   container=False, lifecycle="active", ownership={"kind": "unknown"},
                   location={"kind": "unknown"}, last_confirmed=None)
        args = {"item": cup, "confirmed_new": True, "provenance": ["fixture: a second cup"]}
        with self.assertRaisesRegex(ValueError, "duplicate candidates: \\['cup'\\]"):
            domain.preview(self.state, "r1", "add", args)
        domain.apply_operation(self.state, "r1", "add", {**args, "confirmed_distinct": True})
        self.assertEqual(len(json.loads(self.state.files["personal/inventory/items.json"])["records"]), 2)
        observation = {"id": "obs-x", "kind": "observation", "raw": "Maybe a spare lid",
                       "captured_at": "2026-12-11T15:00:00Z"}
        domain.apply_operation(self.state, "r2", "capture", {"observation": observation, "provenance": ["f"]})
        domain.apply_operation(self.state, "r3", "dismiss", {"observation_id": "obs-x", "provenance": ["f"],
                                                             "confirmed_at": "2026-12-11T16:00:00Z"})
        self.assertEqual(domain.search(self.state, "r4", "spare lid"), [])
        with self.assertRaisesRegex(ValueError, "Unknown inventory observation"):
            domain.preview(self.state, "r4", "dismiss", {"observation_id": "obs-missing", "provenance": ["f"],
                                                         "confirmed_at": "2026-12-11T16:00:00Z"})

    def test_plan_and_complete_move_the_item(self):
        task = {"id": "task-cup", "item_id": "cup", "direction": "relocate",
                "destination": {"kind": "storage", "id": "shelf-b"}}
        domain.apply_operation(self.state, "r1", "plan", {"task": task, "provenance": ["fixture: plan"]})
        complete = {"task_id": "task-cup", "confirmed_at": "2026-12-12T10:00:00Z", "provenance": ["fixture: done"]}
        with self.assertRaisesRegex(ValueError, "needs event_id"):
            domain.preview(self.state, "r2", "complete", complete)
        receipt = domain.apply_operation(self.state, "r2", "complete", {**complete, "event_id": "move-cup"})
        self.assertEqual(receipt["changes"]["movements"], {"added": ["move-cup"]})
        row, = domain.search(self.state, "r3", "blue cup")
        self.assertEqual(row["effective_location"]["id"], "shelf-b")
        self.assertEqual(row["movements"][0]["task_id"], "task-cup")

    def test_missing_routing_refuses_mutation(self):
        self.state.files["AGENTS.md"] = b"unmigrated"
        with self.assertRaisesRegex(ValueError, "routing"):
            domain.apply_operation(self.state, "r1", "move", move_args())


class InventoryThroughCore(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Inventory operations")
        self.core = Core(root, writable=True, can_execute=True)

    def test_agent_can_capture_an_unknown_item_and_find_it(self):
        yes = fixtures.approval(self.core)
        found = self.core.discover(domain="inventory")
        self.assertIn("capture", found["registered_operations"]["inventory"])
        self.assertIn("add", found["registered_operations"]["inventory"])
        args = {"observation": {"id": "obs-lamp", "kind": "observation", "raw": "The desk lamp is in the hall",
                                "captured_at": "2026-12-11T15:00:00Z"}, "provenance": ["fixture: user said"]}
        proposal = self.core.propose_operation("op-1", "capture", args, found["revision"])
        self.assertEqual(proposal["result"]["preview"]["record_id"], "obs-lamp")
        self.core.execute_operation("op-2", "op-1", proposal["revision"], confirmed=True, **yes)
        rows = self.core.get_context("desk lamp", "inventory")["matches"]
        self.assertEqual([row["source_id"] for row in rows], ["obs-lamp"])

    def test_unsupported_operation_points_to_the_fallback(self):
        rev = self.core.discover()["revision"]
        with self.assertRaisesRegex(ValueError, "inventory capture"):
            self.core.propose_operation("op-x", "teleport", {}, rev)

    def test_guidance_offers_capture_and_the_fallback(self):
        steps = self.core.discover(task="add the heater box to my inventory")["guidance"]["steps"]
        self.assertTrue(any("use capture" in step for step in steps))
        self.assertTrue(any("do not refuse or drop it" in step for step in steps))
        query = self.core.discover(task="where is the heater box in my inventory")["guidance"]["steps"]
        self.assertFalse(any("do not refuse" in step for step in query))
