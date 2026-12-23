"""Save provenance Core records itself, so it never depends on an agent remembering to add it.

Each saved input and record carries the local time it was saved (with its UTC offset) and, when
known, which client app saved it (saved_by, from the MCP initialize request), an operator-set app
label (app) and the client's session or thread ID (session). The relay supplies app and session
in the initialize request's _meta. The gateway sets these for the duration of each tool call; Core
reads them at publication time, so a retried operation keeps its first, committed save's values.

Every write also records a writer: the agent and the session that made it, each labelled with where the
value came from (writer()). The stores keep it with each operation's receipt, so every mutating operation
carries one, and stamp() copies it into inputs and records. A value the server establishes itself (a
verified OAuth client, an operator-assigned worker identity, the server's own connection) is preferred
over one the caller states (the relay's app label, the MCP client name). A missing value is recorded as
unknown, never guessed or copied from another write. The writer is provenance only: no permission check,
approval path or standing rule reads it, and failed-call logs and metrics carry at most a count.
"""
import contextvars
from datetime import datetime, timezone
import os
import re
import uuid

CLIENT = contextvars.ContextVar("gizmo_client", default=None)
# The writer of the write being published, set by the store for one transact so every stamp in it agrees.
WRITE = contextvars.ContextVar("gizmo_write", default=None)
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


def connection(name, version, meta=None, *, oauth_client=None, configured_agent=None):
    """What the connection told us about itself; unknown or malformed values are left out.

    oauth_client is the client ID of an access token the server verified; configured_agent is an
    operator-assigned identity from the server's own configuration. Both are server-established."""
    meta = meta if isinstance(meta, dict) else {}
    found = {"saved_by": client_label(name, version), "app": _clean(meta.get(META_APP)),
             "session": _clean(meta.get(META_SESSION)),
             OAUTH_CLIENT: oauth_client if isinstance(oauth_client, str) and oauth_client else None,
             CONFIGURED_AGENT: configured_agent if isinstance(configured_agent, str) and configured_agent else None}
    return {k: v for k, v in found.items() if v} or None


# Saved on inputs and records as the caller stated them (before writer existed); writer labels its sources.
STATED = ("saved_by", "app", "session")
OAUTH_CLIENT = "oauth_client"
CONFIGURED_AGENT = "configured_agent"
AGENT_ENV = "GIZMO_AGENT"
UNKNOWN = "unknown"
SERVER, CALLER = "server", "caller"
_CONNECTION = {}  # pid -> this process's connection ID; a forked child makes its own


def _client():
    client = CLIENT.get()
    if isinstance(client, str):  # older callers set only the client label
        client = {"saved_by": client}
    return client if isinstance(client, dict) else {}


def connection_id():
    """A random ID for this server connection. Local connections are one process each (stdio, or a child
    forked per socket connection), so the ID is made once per process ID."""
    pid = os.getpid()
    if pid not in _CONNECTION:
        _CONNECTION.clear()
        _CONNECTION[pid] = uuid.uuid4().hex[:16]
    return _CONNECTION[pid]


def _server_value(prefix, value):
    """A server-established identity as a writer value: kept when short and plain, otherwise hashed, so a long
    or unusual value is still the server's and never falls back to what the caller states."""
    if _SAFE.fullmatch(value) and len(value) <= 100:
        return f"{prefix}:{value}" if prefix else value
    import hashlib
    return f"{prefix or 'worker'}-sha256:" + hashlib.sha256(value.encode()).hexdigest()[:16]


def _oauth_agent(client_id):
    return _server_value("oauth-client", client_id)


def writer():
    """Who is making the current write: the agent and session, each with its source (server, caller or
    unknown) and the channel it came from (via). Caller-stated values pass _SAFE (at most 120 characters
    from a small set) or are recorded as unknown. Read once per write, at publication."""
    client = _client()
    configured = client.get(CONFIGURED_AGENT) or os.environ.get(AGENT_ENV) or None
    configured = _server_value(None, configured) if configured else None
    if client.get(OAUTH_CLIENT):
        agent = (_oauth_agent(client[OAUTH_CLIENT]), SERVER, "oauth_client")
    elif configured:
        agent = (configured, SERVER, "server_config")
    elif client.get("app"):
        agent = (client["app"], CALLER, "relay_app")
    elif _clean(client.get("saved_by")):
        agent = (client["saved_by"], CALLER, "client_info")
    else:
        agent = (UNKNOWN, UNKNOWN, None)
    if client.get(OAUTH_CLIENT):
        # Remote HTTP is stateless: one server process answers many callers, each request on its own, and
        # the remote gateway drops the relay's hints. There is no session the server can establish.
        session = (UNKNOWN, UNKNOWN, None)
    else:
        session = (connection_id(), SERVER, "connection")
    out = {"agent": agent[0], "agent_source": agent[1], "session": session[0], "session_source": session[1],
           "at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
    if agent[2]:
        out["agent_via"] = agent[2]
    if session[2]:
        out["session_via"] = session[2]
    return out


class OutsideWrite(RuntimeError):
    """The writer was read where no write is being published."""


def current():
    """The writer of the write being published, as its store read it. Only a write has a writer: called
    anywhere else (a read, a record derived at read time) this raises instead of naming whoever is reading."""
    found = WRITE.get()
    if found is None:
        raise OutsideWrite("The writer is read only inside a write.")
    return dict(found)


def unknown():
    """The writer of something no write through Gizmo made, such as a task derived from an older record."""
    return {"agent": UNKNOWN, "agent_source": UNKNOWN, "session": UNKNOWN, "session_source": UNKNOWN}


def stamp():
    """saved_at in local time with its offset, saved_by/app/session when known, and the writer."""
    from core_version import BUILD
    out = {"saved_at": datetime.now().astimezone().isoformat(timespec="seconds"), "core": BUILD["label"]}
    client = _client()
    out.update({key: client[key] for key in STATED if client.get(key)})
    out["writer"] = current()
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
