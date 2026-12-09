"""Explicit workspace backend selection; never silently falls back from PostgreSQL."""
from pathlib import Path
import hashlib
import json


def is_postgres(root):
    return (Path(root) / "postgres.json").exists()


def open_store(root, scope="core", *, role="operator"):
    if is_postgres(root):
        from postgres_store import PostgresStore
        return PostgresStore(root, scope=scope, role=role)
    if scope == "core":
        from store import Store
        return Store(root)
    if scope == "evolution":
        from evolution import EvolutionStore
        return EvolutionStore(root)
    if scope == "work":
        from work_store import WorkStore
        return WorkStore(root)
    raise ValueError("Unknown storage scope.")


def identity(root, profile="read"):
    runtime = Path(__file__).parent
    code_digest = hashlib.sha256(b"".join(p.name.encode() + p.read_bytes() for p in sorted(runtime.glob("*.py")))).hexdigest()
    store = open_store(root, role="reader")
    if is_postgres(root):
        return {"backend": "postgresql", "workspace": store.workspace,
                "connection_profile": profile, "configured_role": json.loads((Path(root)/"postgres.json").read_text()).get("role", "operator"),
                "runtime_sha256": code_digest, "schema_version": 1,
                "revision_scopes": ["core", "evolution", "work"]}
    return {"backend": "git", "connection_profile": profile, "runtime_sha256": code_digest, "revision_scopes": ["core", "evolution", "work"]}
