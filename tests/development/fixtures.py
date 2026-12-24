"""Fictional Git workspaces and state digests for the development tests."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import gizmo_core

HERE = Path(gizmo_core.RUNTIME)


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _git(root, *args, check=True):
    # Core's own Git environment, so a sandbox's GIT_CONFIG_GLOBAL=/dev/null holds here too.
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          env=gizmo_core.load("store").git_env(), check=check).stdout.strip()


def file_state(root):
    """Digest every file under root, excluding the top-level .git directory."""
    root = Path(root)
    files = {}
    for directory, subdirs, names in os.walk(root):
        if Path(directory) == root:
            subdirs[:] = [d for d in subdirs if d != ".git"]
        for name in names:
            path = Path(directory) / name
            files[path.relative_to(root).as_posix()] = _sha256(path.read_bytes())
    return dict(sorted(files.items()))


def workspace_state(root):
    """Record worktree file bytes, the Git index, HEAD and every ref tip."""
    root = Path(root)
    files = file_state(root)
    refs = dict(line.split(" ", 1)[::-1] for line in
                _git(root, "for-each-ref", "--format=%(objectname) %(refname)").splitlines())
    return {"files": files, "index": _sha256((root / ".git" / "index").read_bytes()),
            "head": [_git(root, "symbolic-ref", "HEAD"), _git(root, "rev-parse", "HEAD")], "refs": refs}


def _commit(root, message):
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=Synthetic Operator", "-c", "user.email=operator@example.invalid",
         "commit", "-qm", message)


def synthetic_workspace(root, label):
    """A disposable Git workspace with fictional inventory and recipe records."""
    sys.path.insert(0, str(HERE))
    import recipe_domain
    recipes = recipe_domain.recipes
    root = Path(root)
    inventory = root / "personal/inventory"
    inventory.mkdir(parents=True)
    (root / ".gizmo-workspace").write_text(label + "\n")
    (root / "AGENTS.md").write_text("Use personal/inventory/AGENTS.md for inventory.\n")
    item = dict(id="cup", name="Blue cup", category="kitchen", description="", aliases=[], container=False,
                lifecycle="active", ownership={"kind": "unknown"}, location={"kind": "storage", "id": "shelf-a"},
                last_confirmed=None, provenance=["synthetic fixture"])
    tables = {"items": [item], "tasks": [], "loans": [],
              "locations": [dict(id=key, kind="storage", name=key, aliases=[]) for key in ("shelf-a", "shelf-b")]}
    for table, rows in tables.items():
        (inventory / f"{table}.json").write_text(json.dumps({"schema_version": 1, "records": rows}))
    (inventory / "movements.jsonl").write_bytes(b"")
    state = {table: [] for table in recipes.TABLES}
    state = recipes.transition(state, set(), "add-ingredient", expected_digest=recipes.digest(state),
                               ingredient={"id": "tomato", "name": "Tomato", "aliases": [],
                                           "provenance": ["synthetic ingredient"]})
    revision = {"id": "r1", "name": "Synthetic tomato soup", "created_at": "2026-11-29T12:00:00Z",
                "source": {"kind": "authored", "captured_on": "2026-11-29", "original_text": "Fictional notes"},
                "yield": {"kind": "exact", "value": 2, "unit": "serving"},
                "requirements": [{"id": "tomatoes", "ingredient_ref": {"kind": "ingredient", "id": "tomato"},
                                  "quantity": {"kind": "exact", "value": 400, "unit": "g"},
                                  "measurement_state": {"form": "whole", "portion": "whole"},
                                  "operations": [{"kind": "measure"}], "optional": False,
                                  "original_text": "400 g tomatoes", "interpretation": "confirmed",
                                  "substitutions": []}],
                "instructions": [{"text": "Simmer and blend.", "uses": [{"requirement_id": "tomatoes"}]}],
                "provenance": ["synthetic recipe"]}
    state = recipes.transition(state, set(), "create-recipe", expected_digest=recipes.digest(state),
                               recipe_id="soup", revision=revision)
    folder = root / "personal/recipes"
    folder.mkdir(parents=True)
    for table in recipes.TABLES:
        (folder / f"{table}.json").write_text(json.dumps({"schema_version": 1, "records": state[table]}))
    _git(root, "init", "-q", "-b", "main")
    _commit(root, "Seed synthetic workspace")
    return root


def approval(core, person=None):
    """A fictional user's saved yes, as decisions, operations and identity answers cite it (DR-027). Name the
    person first: saving an input leaves an operation's preview current, creating a handle does not."""
    import uuid
    saved = core.capture_input(
        operation_id=f"op-yes-{uuid.uuid4().hex[:12]}", title="Fictional exchange", input_type="observation",
        content="Fixture agent: Shall I? Fictional owner: Yes.", coverage="full", author="Fictional owner",
        captured="2026-12-05", tags=["fixture"], expected_revision=core.store.read()[0],
        trust="trusted")["result"]["source_id"]
    if person is None:
        person = core.capture_entity(
            operation_id=f"op-owner-{uuid.uuid4().hex[:12]}", label="Workspace keeper", kind="person", sources=[saved],
            expected_revision=core.store.read()[0])["result"]["entity_id"]
    return {"approved_by": person, "approval_sources": [saved]}
