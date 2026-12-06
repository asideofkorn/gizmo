"""Recipe context from the selected Git snapshot and its canonical revision records, and the confirmed
operation that turns a captured input into a canonical recipe."""
from copy import deepcopy
import json
from pathlib import Path
import sys

# Load trusted implementation code from the Core installation, never from the
# data workspace: a release artifact bundles the rules next to this module; a
# checkout keeps them in personal/recipes. Data always comes from the snapshot.
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE if (_HERE / "recipes.py").is_file() else _HERE.parents[1] / "personal/recipes"))
import recipes


def _tables(snapshot):
    paths = set(snapshot.paths("personal/recipes"))
    required = {name: f"personal/recipes/{name}.json" for name in recipes.TABLES}
    if not paths.intersection(required.values()):
        return None
    state = {}
    for name, path in required.items():
        if path not in paths:
            raise ValueError(f"Incomplete recipe snapshot: missing {name}")
        doc = snapshot.read_json(path)
        if (not isinstance(doc, dict) or type(doc.get("schema_version")) is not int
                or doc["schema_version"] != 1 or not isinstance(doc.get("records"), list)):
            raise ValueError(f"Unsupported recipe table: {name}")
        state[name] = doc["records"]
    return state


def is_active(snapshot):
    """Check the same four versioned table envelopes required for recipe reads."""
    return _tables(snapshot) is not None


def validate_ref(snapshot, revision, subject, recipe_revision_id):
    """Reject unsupported subjects and dangling recipe-revision references."""
    state = _tables(snapshot)
    if state is None:
        raise ValueError("Recipes is inactive")
    recipes.resolve_revision(state, recipes.revision_ref(subject, recipe_revision_id))


def search(snapshot, revision, query):
    """Return active recipe revisions and attributable, revision-specific cooking history."""
    state = _tables(snapshot)
    if state is None:
        return []
    matches = []
    candidates = recipes.find(state, "recipes", query)
    if not candidates:
        # A fresh agent may pass the whole question. Preserve ambiguity when
        # it explicitly mentions the names or aliases of multiple recipes.
        question = f" {recipes.normalize(query)} "
        partial = []
        # Ignore framing words and generic ingredient questions when matching
        # fragments of names. Full names and aliases retain priority.
        keywords = set(question.split()) - {
            "a", "an", "and", "for", "from", "how", "i", "in", "is", "my", "of",
            "on", "or", "the", "to", "with", "recipe", "recipes", "salt", "oil",
        }
        for row in state["recipes"]:
            if row.get("kind") != "recipe" or row["lifecycle"] != "active":
                continue
            ref = recipes.revision_ref(row["id"], row["current_revision_id"])
            name = recipes.resolve_revision(state, ref)["name"]
            labels = (name, row["id"], *row["aliases"])
            names = [recipes.normalize(label) for label in labels]
            if any(f" {name} " in question for name in names):
                candidates.append(row)
            else:
                score = max(len(keywords.intersection(name.split())) for name in names)
                if score:
                    partial.append((score, row))
        if not candidates and partial:
            best = max(score for score, _ in partial)
            candidates = [row for score, row in partial if score == best]
    for recipe in candidates:
        ref = recipes.revision_ref(recipe["id"], recipe["current_revision_id"])
        current = recipes.resolve_revision(state, ref)
        matches.append({
            "id": recipe["id"], "source_id": recipe["id"], "revision_id": current["id"],
            "workspace_revision": revision, "domain": "recipes", "kind": "recipe",
            "match_kind": ("name_or_alias" if any(
                f" {recipes.normalize(label)} " in f" {recipes.normalize(query)} "
                for label in (current["name"], recipe["id"], *recipe["aliases"])) else "lexical_overlap"),
            "name": current["name"], "source": current["source"], "yield": current["yield"],
            "requirements": current["requirements"], "instructions": current["instructions"],
            "cooking_instances": [c for c in state["cooking-instances"] if c.get("recipe_ref") == ref],
            "feedback": recipes.feedback_for(state, recipe_ref=ref),
        })
    return matches


BASE = "personal/recipes/"
OPERATION_FORMS = {
    "create_recipe": {
        "required": ["recipe_id", "input_id", "revision", "confirmed_at", "provenance"],
        "optional": ["aliases", "ingredients", "confirmed_distinct"],
        "notes": ("input_id is the source_id of the captured recipe (capture_input). Core fills revision.source "
                  "from that capture (its text and date) unless you supply one, and records the capture in the "
                  "recipe's provenance. List ingredients the recipe needs that don't exist yet in ingredients. "
                  "Keep each requirement's original_text exactly as written; mark inferred amounts "
                  "interpretation=inferred rather than inventing precision. Execute only after the user confirms."),
        "example": {
            "recipe_id": "lentil-soup", "input_id": "input-<sha256 from capture_input>",
            "confirmed_at": "2026-11-30T12:05:00Z", "provenance": ["User confirmed the transcription"],
            "ingredients": [{"id": "red-lentil", "name": "Red lentil", "aliases": [], "provenance": ["Recipe card"]}],
            "revision": {
                "id": "r1", "name": "Weeknight lentil soup", "created_at": "2026-11-30T12:00:00Z",
                "yield": {"kind": "exact", "value": 4, "unit": "serving"},
                "requirements": [{"id": "lentils", "ingredient_ref": {"kind": "ingredient", "id": "red-lentil"},
                                  "quantity": {"kind": "exact", "value": 1, "unit": "cup"},
                                  "measurement_state": {"form": "dry", "portion": "whole"},
                                  "operations": [{"kind": "measure"}], "optional": False,
                                  "original_text": "1 cup red lentils", "interpretation": "confirmed",
                                  "substitutions": []}],
                "instructions": [{"text": "Simmer the lentils for 20 minutes.", "uses": [{"requirement_id": "lentils"}]}],
                "provenance": ["Transcribed from a recipe card"]},
        },
    },
}
ACTIONS = tuple(OPERATION_FORMS)


def _input_text(snapshot, row):
    raw = snapshot.read_bytes(row["path"])
    _, _, body = raw.partition(b"\n---\n")
    return body.decode("utf-8")


def _plan(snapshot, action, args):
    if action not in ACTIONS:
        raise ValueError("Unsupported recipe action")
    form = OPERATION_FORMS[action]
    if set(form["required"]) - args.keys() or args.keys() - set(form["required"]) - set(form["optional"]):
        raise ValueError(f"Expected {form['required']} and optionally {form['optional']} for {action}.")
    input_id = args["input_id"]
    if input_id in (snapshot.get("withdrawn_inputs") or {}):
        raise ValueError("That captured input was withdrawn. Capture the recipe again first.")
    row = (snapshot.get("inputs") or {}).get(input_id)
    if not row:
        raise ValueError("Unknown captured input. Save the recipe with capture_input and pass its source_id as input_id.")
    recipes.timestamp(args["confirmed_at"])
    recipes.text_list(args["provenance"], "Provenance", nonempty=True)
    state = _tables(snapshot) or {name: [] for name in recipes.TABLES}
    revision = deepcopy(args["revision"])
    if not isinstance(revision, dict):
        raise ValueError("revision must be an object; see the create_recipe example.")
    source = dict(revision.get("source") or {})
    url = row.get("source-url")
    source.setdefault("kind", "import" if url else "authored")
    source.setdefault("original_text", _input_text(snapshot, row))
    source.setdefault("captured_on", row["captured"])
    if url:
        source.setdefault("url", url)
        source.setdefault("attribution", row.get("author"))
    revision["source"] = source
    revision["provenance"] = [*(revision.get("provenance") or []), f"input:{input_id}", *args["provenance"]]
    confirmed = args.get("confirmed_distinct", False) is True
    added = []
    for ingredient in args.get("ingredients") or []:
        state = recipes.transition(state, set(), "add-ingredient", expected_digest=recipes.digest(state),
                                   ingredient=ingredient, confirmed_distinct=confirmed)
        added.append(ingredient.get("id"))
    state = recipes.transition(state, set(), "create-recipe", expected_digest=recipes.digest(state),
                               recipe_id=args["recipe_id"], revision=revision, aliases=args.get("aliases", []),
                               confirmed_distinct=confirmed)
    preview = {"action": action, "recipe_id": args["recipe_id"], "name": revision.get("name"),
               "revision_id": revision.get("id"), "input_id": input_id, "new_ingredients": added,
               "source": {k: v for k, v in source.items() if k != "original_text"}}
    changed = {BASE + f"{name}.json": (json.dumps({"schema_version": 1, "records": state[name]},
                                                  indent=2, ensure_ascii=False) + "\n").encode()
               for name in recipes.TABLES}
    return preview, changed


def preview(snapshot, revision, action, arguments):
    result, _ = _plan(snapshot, action, arguments)
    return result


def apply_operation(snapshot, revision, action, arguments):
    result, changed = _plan(snapshot, action, arguments)
    for path, value in changed.items():
        snapshot.write_bytes(path, value)
    return result
