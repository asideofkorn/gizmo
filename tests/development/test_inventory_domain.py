"""Inventory adapter contracts using authored disposable canonical tables."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import inventory_domain as domain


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

    def test_missing_routing_refuses_mutation(self):
        self.state.files["AGENTS.md"] = b"unmigrated"
        with self.assertRaisesRegex(ValueError, "routing"):
            domain.apply_operation(self.state, "r1", "move", move_args())
