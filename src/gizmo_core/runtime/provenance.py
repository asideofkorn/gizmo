"""Save provenance Core records itself, so it never depends on an agent remembering to add it.

Each saved input and record carries the local time it was saved (with its UTC offset) and, when
known, which client app saved it (saved_by, from the MCP initialize request), an operator-set app
label (app) and the client's session or thread ID (session). The relay supplies app and session
in the initialize request's _meta. The gateway sets these for the duration of each tool call; Core
reads them at publication time, so a retried operation keeps its first, committed save's values.
"""
import contextvars
from datetime import datetime
import re

CLIENT = contextvars.ContextVar("gizmo_client", default=None)
# Facts the local relay read from a file for this one call (tools/call _meta), never chat arguments.
FILES = contextvars.ContextVar("gizmo_files", default=None)
META_FILE = "gizmo/file"
META_FILES = "gizmo/files"
_SHA256 = re.compile(r"[0-9a-f]{64}")
META_APP = "gizmo/app"
META_SESSION = "gizmo/session"
_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:/@+-]{0,119}")


def client_label(name, version):
    """'name version' from the MCP initialize request, or just the name."""
    if not name:
        return None
    return f"{name} {version}" if version else str(name)


def _clean(value):
    return value if isinstance(value, str) and _SAFE.fullmatch(value) else None


def connection(name, version, meta=None):
    """What the connection told us about itself; unknown or malformed values are left out."""
    meta = meta if isinstance(meta, dict) else {}
    found = {"saved_by": client_label(name, version), "app": _clean(meta.get(META_APP)),
             "session": _clean(meta.get(META_SESSION))}
    return {k: v for k, v in found.items() if v} or None


def stamp():
    """saved_at in local time with its offset, plus saved_by/app/session when known."""
    from core_version import BUILD
    out = {"saved_at": datetime.now().astimezone().isoformat(timespec="seconds"), "core": BUILD["label"]}
    client = CLIENT.get()
    if isinstance(client, str):  # older callers set only the client label
        client = {"saved_by": client}
    out.update(client or {})
    return out


def _file_fact(value):
    if not isinstance(value, dict) or not isinstance(value.get("sha256"), str) or not _SHA256.fullmatch(value["sha256"]):
        return None
    fact = {"sha256": value["sha256"]}
    for key in ("name", "folder"):
        item = value.get(key)
        if isinstance(item, str) and item.strip() and len(item) <= 255 and "/" not in item and "\\" not in item \
                and not any(ord(c) < 32 for c in item):
            fact[key] = item
    return fact


def files(meta):
    """The relay's file facts from one call's _meta: {"file": {...}} and/or {"files": [...]}, cleaned."""
    meta = meta if isinstance(meta, dict) else {}
    found = {}
    one = _file_fact(meta.get(META_FILE))
    if one:
        found["file"] = one
    many = meta.get(META_FILES)
    if isinstance(many, list):
        cleaned = [_file_fact(item) for item in many[:500]]
        if all(cleaned) and cleaned:
            found["files"] = cleaned
    return found or None


def file_origin(content_sha256):
    """The relay's facts about the file this call saves, only when they describe these exact bytes."""
    found = (FILES.get() or {}).get("file")
    if not found or found["sha256"] != content_sha256 or "name" not in found:
        return None
    return {"original_filename": found["name"], **({"source_folder": found["folder"]} if "folder" in found else {})}
