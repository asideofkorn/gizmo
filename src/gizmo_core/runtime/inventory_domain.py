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
# Every operation the rules implement, in the form the rules enforce (see rules.OPERATIONS).
OPERATION_FORMS = rules.OPERATIONS
ACTIONS = tuple(OPERATION_FORMS)
LEDGERS = ("movements", "corrections")
# Arguments that name an existing record, and the table it must be in.
REFERENCES = {"item_id": "items", "observation_id": "observations", "task_id": "tasks", "loan_id": "loans"}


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
    # Pending observations are reports not yet tied to an item; return them so a captured report can be found.
    words = set(rules.normalize(query).split())
    for row in tables.get("observations", []):
        if (row["status"] == "pending" and words
                and words <= set(rules.normalize(row["raw"]).split())):
            results.append({
                "source_id": row["id"], "revision": revision, "domain": "inventory",
                "kind": "pending_observation", "raw": row["raw"], "captured_at": row["captured_at"],
                "candidate_item_ids": row.get("candidate_item_ids", []),
                "next_step": "Resolve with propose_operation(action=\"reconcile\") or \"dismiss\" once the user confirms.",
            })
    return results


def _changes(before, after):
    old = {row["id"]: row for row in before}
    added = [row["id"] for row in after if row["id"] not in old]
    updated = [row["id"] for row in after if row["id"] in old and row != old[row["id"]]]
    return {k: v for k, v in (("added", added), ("updated", updated)) if v}


def _plan(state, action, args):
    if action not in ACTIONS:
        raise ValueError("Unsupported inventory action. Inventory operations: " + ", ".join(ACTIONS))
    if not isinstance(args, dict):
        raise ValueError("Inventory arguments must be an object")
    tables, docs, ledgers, people, places = _snapshot(state)
    for field, table in REFERENCES.items():
        key = args.get(field)
        if field in args and not (isinstance(key, str) and any(row["id"] == key for row in tables.get(table, []))):
            kind = {"items": "item", "observations": "observation", "tasks": "task", "loans": "loan"}[table]
            raise ValueError(f"Unknown inventory {kind}. Look up the {kind} in this workspace and use its "
                             f"source ID as {field}.")
    try:
        result = rules.transition(tables, people, places, action, **args)
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Invalid inventory {action}: a record is missing or has a malformed field ({exc}). "
                         "See the operation's form and example in discover(domain=\"inventory\").") from None
    changes, changed = {}, {}
    for name in (*rules.TABLES, "observations"):
        before, after = tables.get(name, []), result.get(name, [])
        if after == before:
            continue
        changes[name] = _changes(before, after)
        doc = docs.get(name, {"schema_version": 1})
        changed[BASE + name + ".json"] = (json.dumps({**doc, "records": after}, indent=2, ensure_ascii=False)
                                          + "\n").encode()
    for name in LEDGERS:
        before, after = tables.get(name, []), result.get(name, [])
        if after == before:
            continue
        if after[:len(before)] != before:
            raise ValueError(f"Inventory {name} are append-only")
        changes[name] = {"added": [row["id"] for row in after[len(before):]]}
        old = ledgers.get(name, b"")
        separator = b"\n" if old and not old.endswith(b"\n") else b""
        lines = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in after[len(before):])
        changed[BASE + name + ".jsonl"] = old + separator + lines.encode()
    items = rules.keyed(result["items"])
    touched = [key for change in changes.get("items", {}).values() for key in change]
    preview = {"action": action, "changes": changes,
               "items": [{"source_id": key, "name": items[key]["name"], "location": items[key]["location"],
                          "lifecycle": items[key]["lifecycle"]} for key in touched]}
    if len(touched) == 1:
        preview.update(source_id=touched[0], location=items[touched[0]]["location"])
    records = [key for name, change in changes.items() if name != "items" for key in change.get("added", [])]
    if len(records) == 1:
        preview["record_id"] = records[0]
    return preview, changed


def preview(state, revision, action, arguments):
    result, _ = _plan(state, action, arguments)
    return result


def apply_operation(state, revision, action, arguments):
    result, changed = _plan(state, action, arguments)
    for path, value in changed.items():
        state.write_bytes(path, value)
    return result
