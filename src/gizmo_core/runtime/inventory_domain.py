"""Inventory operations over one pinned Core snapshot, using the canonical rules."""
import json
from pathlib import Path
import sys

# Load trusted implementation code from the Core installation, never from the
# data workspace: a release artifact bundles the rules next to this module; a
# checkout keeps them in personal/inventory. Data always comes from the snapshot.
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE if (_HERE / "inventory.py").is_file() else _HERE.parents[1] / "personal/inventory"))
import inventory as rules

BASE = "personal/inventory/"
OPERATION_FORMS = {
    "move": {
        "required": ["item_id", "provenance", "confirmed_at", "destination", "event_id"],
        "optional": ["moved_at"],
        "example": {"item_id": "cup", "event_id": "move-cup", "destination": {"kind": "storage", "id": "shelf-b"},
                    "provenance": ["User confirmed transfer"], "confirmed_at": "2026-11-29T12:00:00Z"},
    },
    "correct": {
        "required": ["item_id", "provenance", "confirmed_at", "correction_id"],
        "optional": ["destination", "name", "movement_id"],
        "example": {"item_id": "cup", "correction_id": "correct-cup", "movement_id": "move-cup",
                    "destination": {"kind": "unknown"}, "provenance": ["User invalidated reported move"],
                    "confirmed_at": "2026-11-29T13:00:00Z"},
    },
}
ACTIONS = tuple(OPERATION_FORMS)


def _snapshot(state):
    paths = set(state.paths("personal/inventory"))
    if "AGENTS.md" not in state.paths("AGENTS.md") or b"personal/inventory/AGENTS.md" not in state.read_bytes("AGENTS.md"):
        raise ValueError("Inventory routing is inactive in this workspace")
    tables, docs, ledgers = {}, {}, {}
    for name in (*rules.TABLES, "observations"):
        path = BASE + name + ".json"
        if path not in paths:
            if name == "observations":
                continue
            raise ValueError("Inventory is inactive: missing " + path)
        doc = json.loads(state.read_bytes(path))
        rules.require(doc["schema_version"] == 1, "Unsupported inventory schema")
        docs[name] = doc
        tables[name] = doc["records"]
    for name in ("movements", "corrections"):
        path = BASE + name + ".jsonl"
        if path not in paths:
            if name == "corrections":
                continue
            raise ValueError("Inventory is inactive: missing " + path)
        ledger = state.read_bytes(path)
        ledgers[name] = ledger
        tables[name] = [json.loads(line) for line in ledger.splitlines()]

    person_ids = set()
    for item in tables["items"]:
        person_ids.update(item["ownership"].get("person_ids", []))
        if "gift_from" in item:
            person_ids.add(item["gift_from"])
    for loan in tables["loans"]:
        person_ids.update(loan["borrower_ids"])
        person_ids.update(loan.get("lender_ids", []))
    people = {}
    for path in state.paths("personal/people"):
        key = Path(path).stem
        if path == f"personal/people/{key}.json" and key in person_ids:
            row = json.loads(state.read_bytes(path))
            if row.get("id") == key and isinstance(row.get("name"), str):
                people[key] = row
    places = set()
    place_paths = set(state.paths("personal/places"))
    for loc in tables["locations"]:
        key = loc["id"]
        path = f"personal/places/{key}.json"
        if loc["kind"] == "place" and path in place_paths and json.loads(state.read_bytes(path)).get("id") == key:
            places.add(key)
    return tables, docs, ledgers, people, places


def search(state, revision, query):
    tables, _, _, people, places = _snapshot(state)
    rules.validate(tables, people, places)
    items = rules.keyed(tables["items"])
    results = []
    for key in rules.resolve(items, query):
        item = items[key]
        chain = {key}
        location = item["location"]
        while location["kind"] == "container":
            parent = location["id"]
            chain.add(parent)
            location = items[parent]["location"]
        results.append({
            "source_id": key, "revision": revision, "domain": "inventory", "name": item["name"],
            "location": item["location"], "effective_location": location,
            "last_confirmed": item["last_confirmed"], "uncertainty": item.get("uncertainty"),
            "movements": [m for m in rules.current_movements(tables) if m["item_id"] in chain],
            "corrections": [c for c in tables.get("corrections", []) if c["item_id"] in chain],
        })
    return results


def _plan(state, action, args):
    if action not in ACTIONS:
        raise ValueError("Unsupported inventory action")
    required = set(OPERATION_FORMS[action]["required"])
    optional = set(OPERATION_FORMS[action]["optional"])
    if required - args.keys() or args.keys() - required - optional:
        raise ValueError("Unexpected or missing inventory arguments")
    tables, docs, ledgers, people, places = _snapshot(state)
    item_id = args["item_id"]
    if not isinstance(item_id, str) or not any(item["id"] == item_id for item in tables["items"]):
        raise ValueError("Unknown inventory item. Look up the item in this workspace and use its source ID as item_id.")
    result = rules.transition(tables, people, places, action, **args)
    item = rules.keyed(result["items"])[args["item_id"]]
    preview = {"action": action, "source_id": item["id"], "location": item["location"],
               "record_id": args["event_id" if action == "move" else "correction_id"]}
    changed = {BASE + "items.json": (json.dumps({**docs["items"], "records": result["items"]},
                                                indent=2, ensure_ascii=False) + "\n").encode()}
    ledger = "movements" if action == "move" else "corrections"
    old = ledgers.get(ledger, b"")
    separator = b"\n" if old and not old.endswith(b"\n") else b""
    line = json.dumps(result[ledger][-1], ensure_ascii=False) + "\n"
    changed[BASE + ledger + ".jsonl"] = old + separator + line.encode()
    return preview, changed


def preview(state, revision, action, arguments):
    result, _ = _plan(state, action, arguments)
    return result


def apply_operation(state, revision, action, arguments):
    result, changed = _plan(state, action, arguments)
    for path, value in changed.items():
        state.write_bytes(path, value)
    return result
