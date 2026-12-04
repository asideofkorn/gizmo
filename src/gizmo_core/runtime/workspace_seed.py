"""Create and inspect a new, independent personal workspace from a committed snapshot."""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

import inventory_domain
import recipe_domain
from store import Store

MANIFEST = ".gizmo-seed.json"
DOMAINS = ("recipes", "inventory")


def git(root, *args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", "-C", root, *args], input=data, capture_output=True,
                          check=True, env=env).stdout


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


class Files(dict):
    def paths(self, prefix):
        return [path for path in self if path.startswith(prefix)]

    def read_bytes(self, path):
        return self[path]

    def read_json(self, path):
        return json.loads(self[path])


@dataclass
class Seed:
    source: Path
    files: Files
    manifest: dict


def person_refs(value):
    if isinstance(value, dict):
        if value.get("kind") == "person":
            yield value["id"]
        for child in value.values():
            yield from person_refs(child)
    elif isinstance(value, list):
        for child in value:
            yield from person_refs(child)


def counts(snapshot, domains):
    result = {}
    if "recipes" in domains:
        tables = recipe_domain._tables(snapshot)
        if tables is None:
            raise ValueError("Missing recipe tables")
        people = {Path(path).stem for path in snapshot.paths("personal/people/")}
        recipe_domain.recipes.validate(tables, people)
        result["recipes"] = {key: len(rows) for key, rows in tables.items()}
    if "inventory" in domains:
        tables, _, _, people, places = inventory_domain._snapshot(snapshot)
        inventory_domain.rules.validate(tables, people, places)
        result["inventory"] = {key: len(rows) for key, rows in tables.items()}
    return result


def plan(source, ref, domains):
    source = Path(source).resolve(strict=True)
    if Path(os.fsdecode(git(source, "rev-parse", "--show-toplevel")).rstrip("\n")) != source:
        raise ValueError("Select the source repository root.")
    domains = sorted(set(domains))
    if not domains or set(domains) - set(DOMAINS):
        raise ValueError("Select recipes or inventory or both.")
    rev = git(source, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
    entries = {}
    for line in git(source, "ls-tree", "-rz", rev, "--", "personal", "AGENTS.md").split(b"\0"):
        if line:
            header, name = line.split(b"\t", 1)
            entries[os.fsdecode(name)] = header.split()

    def blob(path):
        entry = entries.get(path)
        if not entry or entry[0] not in (b"100644", b"100755") or entry[1] != b"blob":
            raise ValueError(f"Missing regular source file: {path}")
        return git(source, "cat-file", "blob", entry[2])

    files = Files()
    people, places = set(), set()
    if "recipes" in domains:
        for name in recipe_domain.recipes.TABLES:
            path = f"personal/recipes/{name}.json"
            files[path] = blob(path)
            people.update(person_refs(files.read_json(path)["records"]))
    if "inventory" in domains:
        guide = "personal/inventory/AGENTS.md"
        if guide.encode() not in blob("AGENTS.md"):
            raise ValueError("Source inventory routing is inactive.")
        files["AGENTS.md"] = f"Use {guide} for inventory.\n".encode()
        files[guide] = b"Use Core inventory tools for inventory reads and reviewed changes.\n"
        names = [name + ".json" for name in inventory_domain.rules.TABLES] + ["movements.jsonl"]
        names += [name for name in ("observations.json", "corrections.jsonl")
                  if inventory_domain.BASE + name in entries]
        for name in names:
            path = inventory_domain.BASE + name
            files[path] = blob(path)
        for item in files.read_json(inventory_domain.BASE + "items.json")["records"]:
            people.update(item["ownership"].get("person_ids", []))
            if "gift_from" in item:
                people.add(item["gift_from"])
        for row in files.read_json(inventory_domain.BASE + "loans.json")["records"]:
            people.update(row["borrower_ids"])
            people.update(row.get("lender_ids", []))
        for row in files.read_json(inventory_domain.BASE + "locations.json")["records"]:
            if row["kind"] == "place":
                places.add(row["id"])
    for group, ids in (("people", people), ("places", places)):
        for key in sorted(ids):
            if not isinstance(key, str) or not key or Path(key).name != key or "\\" in key or key in (".", ".."):
                raise ValueError("Invalid linked identity ID.")
            path = f"personal/{group}/{key}.json"
            row = json.loads(blob(path))
            if row.get("id") != key or (group == "people" and not isinstance(row.get("name"), str)):
                raise ValueError(f"Invalid linked identity: {path}")
            files[path] = encode({field: row[field] for field in ("id", "name") if field in row})
    manifest = {"format": 1, "source_revision": rev, "domains": domains, "counts": counts(files, domains),
                "files": {path: hashlib.sha256(data).hexdigest() for path, data in sorted(files.items())}}
    return Seed(source, files, manifest)


def materialize(seed, workspace):
    path = Path(workspace).expanduser()
    dest = path.parent.resolve(strict=True) / path.name
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(dest)
    if dest.is_relative_to(seed.source):
        raise ValueError("Choose a destination outside the source repository.")
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "workspace"
        stage.mkdir(mode=0o700)
        git(stage, "init", "-q", "--template=", "-b", "seed")
        files = {**seed.files, ".gizmo-workspace": b"Personal workspace\n", MANIFEST: encode(seed.manifest)}
        for name, raw in files.items():
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            oid = git(stage, "hash-object", "-w", "--stdin", data=raw).decode().strip()
            git(stage, "update-index", "--add", "--cacheinfo", "100644", oid, name)
        tree = git(stage, "write-tree").decode().strip()
        commit = git(stage, "-c", "user.name=Gizmo Core", "-c", "user.email=gizmo@localhost",
                     "commit-tree", tree, "-m", "Seed personal workspace").decode().strip()
        git(stage, "update-ref", "HEAD", commit)
        inspect_workspace(stage)
        dest.mkdir(mode=0o700)  # Atomically reserve the absent destination.
        try:
            stage.rename(dest)
        except OSError:
            dest.rmdir()
            raise


def inspect_workspace(path):
    revision, snapshot = Store(path).read()
    manifest = snapshot.read_json(MANIFEST)
    return {"source_revision": manifest["source_revision"], "core_revision": revision,
            "domains": manifest["domains"], "counts": counts(snapshot, manifest["domains"]),
            "core_events": len(snapshot.get("events", {})), "raw_inputs": len(snapshot.get("inputs", {})),
            "changed_seed_files": [path for path, digest in manifest["files"].items()
                                   if path not in snapshot.paths(path)
                                   or hashlib.sha256(snapshot.read_bytes(path)).hexdigest() != digest]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "create"):
        sub = actions.add_parser(action)
        sub.add_argument("--source", type=Path, required=True)
        sub.add_argument("--ref", default="HEAD")
        sub.add_argument("--domains", choices=DOMAINS, nargs="+", required=True)
        if action == "create":
            sub.add_argument("--workspace", required=True, type=Path)
    actions.add_parser("inspect").add_argument("--workspace", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.action == "inspect":
            result = inspect_workspace(args.workspace)
        else:
            seed = plan(args.source, args.ref, args.domains)
            result = seed.manifest
            if args.action == "create":
                materialize(seed, args.workspace)
                result = inspect_workspace(args.workspace)
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Workspace seed failed: {exc}\n")


if __name__ == "__main__":
    main()
