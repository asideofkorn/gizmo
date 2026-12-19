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


def _referenced_people(value):
    """Every person a recipe table names, verified or still a candidate."""
    if isinstance(value, dict):
        if value.get("kind") == "person" and isinstance(value.get("id"), str):
            yield value["id"]
        elif value.get("kind") == "unresolved-person" and isinstance(value.get("candidate_ids"), list):
            yield from (key for key in value["candidate_ids"] if isinstance(key, str))
        for child in value.values():
            yield from _referenced_people(child)
    elif isinstance(value, list):
        for child in value:
            yield from _referenced_people(child)


def _person_ids(snapshot, state):
    """The referenced people whose canonical record is in this snapshot.

    Recipes revalidate every attribution on each change, so the check must see the
    workspace's people records; an empty set rejects any catalog with cooking history.
    Only referenced people are read, never the whole people directory."""
    verified = set()
    for key in sorted(set(_referenced_people(state))):
        if not recipes.slug(key):
            continue
        path = f"personal/people/{key}.json"
        if path not in snapshot.paths(path):
            continue
        try:
            row = json.loads(snapshot.read_bytes(path))
        except (ValueError, FileNotFoundError):
            continue
        if isinstance(row, dict) and row.get("id") == key and recipes.text(row.get("name")):
            verified.add(key)
    return verified


def is_active(snapshot):
    """Check the same four versioned table envelopes required for recipe reads."""
    return _tables(snapshot) is not None


def validate_ref(snapshot, revision, subject, recipe_revision_id):
    """Reject unsupported subjects and dangling recipe-revision references."""
    state = _tables(snapshot)
    if state is None:
        raise ValueError("Recipes is inactive")
    recipes.resolve_revision(state, recipes.revision_ref(subject, recipe_revision_id))


def current_ref(snapshot, recipe_id):
    """The recipe_id@revision_id reference for a catalog recipe's current revision, or None."""
    state = _tables(snapshot)
    row = next((r for r in (state or {}).get("recipes", [])
                if isinstance(r, dict) and r.get("id") == recipe_id and r.get("kind") == "recipe"), None)
    return f"{recipe_id}@{row['current_revision_id']}" if row and row.get("current_revision_id") else None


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
_REVISION_EXAMPLE = {
    "id": "r1", "name": "Weeknight lentil soup", "created_at": "2026-11-30T12:00:00Z",
    "yield": {"kind": "exact", "value": 4, "unit": "serving"},
    "requirements": [{"id": "lentils", "ingredient_ref": {"kind": "ingredient", "id": "red-lentil"},
                      "quantity": {"kind": "exact", "value": 1, "unit": "cup"},
                      "measurement_state": {"form": "dry", "portion": "whole"},
                      "operations": [{"kind": "measure"}], "optional": False,
                      "original_text": "1 cup red lentils", "interpretation": "confirmed",
                      "substitutions": []}],
    "instructions": [{"text": "Simmer the lentils for 20 minutes.", "uses": [{"requirement_id": "lentils"}]}],
    "provenance": ["Transcribed from a recipe card"]}
OPERATION_FORMS = {
    "create_recipe": {
        "required": ["recipe_id", "input_id", "revision", "confirmed_at", "provenance"],
        "optional": ["aliases", "ingredients", "confirmed_distinct"],
        "notes": ("input_id is the source_id of the captured recipe (capture_input). Core fills revision.source "
                  "from that capture (its text and date) unless you supply one, and records the capture in the "
                  "recipe's provenance. List ingredients the recipe needs that don't exist yet in ingredients; "
                  "reuse existing ingredient IDs (the preview lists close matches). Keep each requirement's "
                  "original_text exactly as written; mark inferred amounts interpretation=inferred rather than "
                  "inventing precision. A preview reports every problem it finds at once. Execute only after "
                  "the user confirms."),
        "example": {
            "recipe_id": "lentil-soup", "input_id": "input-<sha256 from capture_input>",
            "confirmed_at": "2026-11-30T12:05:00Z", "provenance": ["User confirmed the transcription"],
            "ingredients": [{"id": "red-lentil", "name": "Red lentil", "aliases": [], "provenance": ["Recipe card"]}],
            "revision": _REVISION_EXAMPLE,
        },
    },
    "revise_recipe": {
        "required": ["recipe_id", "revision", "correction_reason", "confirmed_at", "provenance"],
        "optional": ["input_id", "ingredients", "confirmed_distinct"],
        "notes": ("Publishes a new revision of an existing catalog recipe and makes it current; earlier revisions, "
                  "and cooking history or feedback pinned to them, are kept. Give the complete new revision with a "
                  "new id (for example r2): name, yield, requirements and instructions. The recipe's original "
                  "source carries over and cannot change; pass input_id to cite a capture holding corrected text "
                  "(for example a recipe the user pasted). correction_reason says why it changed. Execute only "
                  "after the user confirms the previewed changes."),
        "example": {
            "recipe_id": "lentil-soup", "correction_reason": "Use the wording from the user's pasted card",
            "input_id": "input-<sha256 of the pasted text>", "confirmed_at": "2026-12-01T09:00:00Z",
            "provenance": ["User confirmed the corrected steps"], "revision": {**_REVISION_EXAMPLE, "id": "r2"},
        },
    },
    "record_feedback": {
        "required": ["recipe_id", "feedback_id", "original_text", "reported_on", "person_id", "confirmed_at", "provenance"],
        "optional": ["revision_id", "basis", "uncertainty", "input_id"],
        "notes": ("Records what someone said about a catalog recipe (for example a rating such as \"(Great)\"), "
                  "attributed to a verified person ID and pinned to a recipe revision (default: the current one). "
                  "original_text keeps their exact words; basis is reported (they said it) or inferred. "
                  "Execute only after the user confirms."),
        "example": {
            "recipe_id": "lentil-soup", "feedback_id": "lentil-soup-rating-1", "original_text": "(Great)",
            "reported_on": "2026-12-07", "person_id": "ck-<verified person>", "confirmed_at": "2026-12-07T10:00:00Z",
            "input_id": "input-<capture where they said it>", "provenance": ["Rating from the user's recipe doc"],
        },
    },
    "archive_recipe": {
        "required": ["recipe_id", "reason", "confirmed_at", "provenance"],
        "optional": [],
        "notes": ("Retires a catalog recipe the user no longer wants: it stops appearing as active, and its "
                  "revisions, cooking history and feedback stay. Execute only after the user confirms."),
        "example": {"recipe_id": "lentil-soup", "reason": "No longer makes it", "confirmed_at": "2026-12-07T10:00:00Z",
                    "provenance": ["User asked to retire it"]},
    },
}
ACTIONS = tuple(OPERATION_FORMS)


def _input_text(snapshot, row):
    raw = snapshot.read_bytes(row["path"])
    _, _, body = raw.partition(b"\n---\n")
    return body.decode("utf-8")


def _captured(snapshot, input_id):
    if input_id in (snapshot.get("withdrawn_inputs") or {}):
        raise ValueError("That captured input was withdrawn. Capture it again first.")
    row = (snapshot.get("inputs") or {}).get(input_id)
    if not row:
        raise ValueError("Unknown captured input. Save the text with capture_input and pass its source_id as input_id.")
    return row


def _similar_ingredients(state, label):
    words = set(recipes.normalize(label.replace("-", " ")).split())
    found = []
    for row in state["ingredients"]:
        names = [row["name"], *row.get("aliases", []), row["id"].replace("-", " ")]
        if row.get("lifecycle") == "active" and any(words & set(recipes.normalize(n).split()) for n in names):
            found.append(row["id"])
    return sorted(found)[:5]


def _precheck(state, revision, new_ingredients, confirmed_distinct):
    """Every problem a preview can see before the full validator, so one round fixes them all."""
    problems = []
    if not isinstance(revision, dict):
        return ["revision must be an object; see this operation's example."]
    units = ", ".join(sorted(recipes.UNITS))
    known = {row["id"] for row in state["ingredients"] if row.get("lifecycle") == "active"}
    for ingredient in new_ingredients or []:
        if not isinstance(ingredient, dict) or not ingredient.get("id"):
            problems.append("Each new ingredient needs an id, name, aliases and provenance.")
            continue
        if ingredient["id"] in known:
            problems.append(f"Ingredient {ingredient['id']} already exists; reference it instead of adding it.")
            continue
        matches = recipes.exact_name_matches(state, "ingredients", ingredient["id"], ingredient.get("name", ""),
                                             ingredient.get("aliases", []))
        if matches and not confirmed_distinct:
            problems.append(f"New ingredient {ingredient['id']} matches existing {matches}; reuse one of those IDs, "
                            "or pass confirmed_distinct=true if it really is different.")
        known.add(ingredient["id"])

    def check_quantity(label, quantity):
        if isinstance(quantity, dict) and quantity.get("kind") != "qualitative" and quantity.get("unit") not in recipes.UNITS:
            problems.append(f"{label}: unit {quantity.get('unit')!r} is not supported; use one of: {units}.")

    check_quantity("yield", revision.get("yield"))
    requirement_ids = set()
    for row in revision.get("requirements") or []:
        if not isinstance(row, dict):
            problems.append("Each requirement must be an object.")
            continue
        label = f"requirement {row.get('id')}"
        requirement_ids.add(row.get("id"))
        check_quantity(label, row.get("quantity"))
        ref = row.get("ingredient_ref") or {}
        if ref.get("kind") == "ingredient" and ref.get("id") not in known:
            hint = _similar_ingredients(state, str(ref.get("id")))
            problems.append(f"{label}: unknown ingredient {ref.get('id')!r}"
                            + (f"; existing matches: {hint}" if hint else "; add it under ingredients"))
        if not recipes.text(row.get("original_text")):
            problems.append(f"{label}: original_text must keep the ingredient line as written.")
    for number, step in enumerate(revision.get("instructions") or [], 1):
        for use in (step.get("uses") or []) if isinstance(step, dict) else []:
            if use.get("requirement_id") not in requirement_ids:
                problems.append(f"instruction {number}: uses unknown requirement {use.get('requirement_id')!r}.")
    return problems


def _raise_all(problems):
    if problems:
        listed = " ".join(f"({n}) {p}" for n, p in enumerate(problems, 1))
        raise ValueError(f"Found {len(problems)} problem{'s' if len(problems) > 1 else ''}: {listed}")


def _add_ingredients(state, people, ingredients, confirmed):
    added = []
    for ingredient in ingredients or []:
        state = recipes.transition(state, people, "add-ingredient", expected_digest=recipes.digest(state),
                                   ingredient=ingredient, confirmed_distinct=confirmed)
        added.append(ingredient.get("id"))
    return state, added


def _active_recipe(state, recipe_id):
    row = next((r for r in state["recipes"] if r["id"] == recipe_id and r.get("kind") == "recipe"), None)
    if row is None:
        raise ValueError(f"No catalog recipe {recipe_id!r}; find it with get_context(domain='recipes').")
    if row["lifecycle"] != "active":
        raise ValueError(f"Recipe {recipe_id} is archived.")
    return row


def _requirement_changes(old, new):
    before = {r["id"]: r.get("original_text") for r in old.get("requirements", [])}
    after = {r["id"]: r.get("original_text") for r in new.get("requirements", [])}
    return {"added": sorted(set(after) - set(before)), "removed": sorted(set(before) - set(after)),
            "changed": sorted(k for k in set(before) & set(after) if before[k] != after[k]),
            "instructions": {"before": len(old.get("instructions", [])), "after": len(new.get("instructions", []))}}


def _plan_create(snapshot, state, people, args):
    input_id = args["input_id"]
    row = _captured(snapshot, input_id)
    revision = deepcopy(args["revision"])
    confirmed = args.get("confirmed_distinct", False) is True
    _raise_all(_precheck(state, revision, args.get("ingredients"), confirmed))
    source = dict(revision.get("source") or {})
    url = row.get("source-url")
    source.setdefault("kind", "import" if url else "authored")
    source.setdefault("original_text", _input_text(snapshot, row))
    # A recipe keeps the input's date; an undated input gives an unknown date, never an invented one.
    source.setdefault("captured_on", row["captured"][:10] if row.get("captured") else None)
    if url:
        source.setdefault("url", url)
        source.setdefault("attribution", row.get("author"))
    revision["source"] = source
    revision["provenance"] = [*(revision.get("provenance") or []), f"input:{input_id}", *args["provenance"]]
    state, added = _add_ingredients(state, people, args.get("ingredients"), confirmed)
    state = recipes.transition(state, people, "create-recipe", expected_digest=recipes.digest(state),
                               recipe_id=args["recipe_id"], revision=revision, aliases=args.get("aliases", []),
                               confirmed_distinct=confirmed)
    return state, {"recipe_id": args["recipe_id"], "name": revision.get("name"), "revision_id": revision.get("id"),
                   "input_id": input_id, "new_ingredients": added,
                   "source": {k: v for k, v in source.items() if k != "original_text"}}


def _plan_revise(snapshot, state, people, args):
    recipe = _active_recipe(state, args["recipe_id"])
    previous = recipe["revisions"][-1]
    revision = deepcopy(args["revision"])
    confirmed = args.get("confirmed_distinct", False) is True
    problems = _precheck(state, revision, args.get("ingredients"), confirmed)
    if not recipes.text(args["correction_reason"]):
        problems.append("correction_reason must say why the recipe changed.")
    if isinstance(revision, dict):
        if revision.get("id") in {r["id"] for r in recipe["revisions"]}:
            problems.append(f"Revision id {revision.get('id')!r} is already used; pick a new one such as "
                            f"r{len(recipe['revisions']) + 1}.")
        if "source" in revision and revision["source"] != previous.get("source"):
            problems.append("The recipe's source can't change between revisions; leave source out and cite the "
                            "corrected text with input_id.")
        revision.pop("source", None)
        revision.setdefault("created_at", args["confirmed_at"])
    _raise_all(problems)
    revision["provenance"] = [*(revision.get("provenance") or []),
                              *([f"input:{args['input_id']}"] if args.get("input_id") else []), *args["provenance"]]
    if args.get("input_id"):
        _captured(snapshot, args["input_id"])
    state, added = _add_ingredients(state, people, args.get("ingredients"), confirmed)
    state = recipes.transition(state, people, "revise-recipe", expected_digest=recipes.digest(state),
                               recipe_id=args["recipe_id"], revision=revision,
                               correction_reason=args["correction_reason"])
    return state, {"recipe_id": args["recipe_id"], "name": revision.get("name"),
                   "previous_revision_id": previous["id"], "revision_id": revision.get("id"),
                   "correction_reason": args["correction_reason"], "input_id": args.get("input_id"),
                   "new_ingredients": added, "changes": _requirement_changes(previous, revision)}


def _plan_feedback(snapshot, state, people, args):
    recipe = _active_recipe(state, args["recipe_id"])
    revision_id = args.get("revision_id") or recipe["current_revision_id"]
    basis = args.get("basis", "reported")
    if basis not in ("reported", "inferred"):
        raise ValueError("basis is reported (they said it) or inferred.")
    provenance = list(args["provenance"])
    if args.get("input_id"):
        _captured(snapshot, args["input_id"])
        provenance.append(f"input:{args['input_id']}")
    row = {"id": args["feedback_id"], "status": "recorded", "reported_on": args["reported_on"],
           "original_text": args["original_text"], "basis": basis, "uncertainty": args.get("uncertainty"),
           "person_ref": {"kind": "person", "id": args["person_id"]},
           "recipe_ref": recipes.revision_ref(args["recipe_id"], revision_id), "provenance": provenance}
    people = people | _person_ids(snapshot, {"feedback": [row]})
    state = recipes.transition(state, people, "record-feedback", expected_digest=recipes.digest(state), feedback=row)
    return state, {"recipe_id": args["recipe_id"], "revision_id": revision_id, "feedback_id": args["feedback_id"],
                   "original_text": args["original_text"], "person_id": args["person_id"], "basis": basis}


def _plan_archive(snapshot, state, people, args):
    _active_recipe(state, args["recipe_id"])
    if not recipes.text(args["reason"]):
        raise ValueError("reason must say why the recipe is retired.")
    state = recipes.transition(state, people, "archive-recipe", expected_digest=recipes.digest(state),
                               recipe_id=args["recipe_id"], archived_at=args["confirmed_at"],
                               provenance=[args["reason"], *args["provenance"]])
    return state, {"recipe_id": args["recipe_id"], "archived_at": args["confirmed_at"], "reason": args["reason"]}


_PLANNERS = {"create_recipe": _plan_create, "revise_recipe": _plan_revise,
             "record_feedback": _plan_feedback, "archive_recipe": _plan_archive}


def _plan(snapshot, action, args):
    if action not in ACTIONS:
        raise ValueError("Unsupported recipe action")
    form = OPERATION_FORMS[action]
    if set(form["required"]) - args.keys() or args.keys() - set(form["required"]) - set(form["optional"]):
        raise ValueError(f"Expected {form['required']} and optionally {form['optional']} for {action}.")
    recipes.timestamp(args["confirmed_at"])
    recipes.text_list(args["provenance"], "Provenance", nonempty=True)
    state = _tables(snapshot) or {name: [] for name in recipes.TABLES}
    people = _person_ids(snapshot, state)
    state, preview = _PLANNERS[action](snapshot, state, people, args)
    changed = {BASE + f"{name}.json": (json.dumps({"schema_version": 1, "records": state[name]},
                                                  indent=2, ensure_ascii=False) + "\n").encode()
               for name in recipes.TABLES}
    return {"action": action, **preview}, changed


def preview(snapshot, revision, action, arguments):
    result, _ = _plan(snapshot, action, arguments)
    return result


def apply_operation(snapshot, revision, action, arguments):
    result, changed = _plan(snapshot, action, arguments)
    for path, value in changed.items():
        snapshot.write_bytes(path, value)
    return result
