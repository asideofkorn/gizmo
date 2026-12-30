"""Name a workspace to the agent: an operator-set label and MCP server name (--label, --server-name).

When one agent session connects to two Gizmo servers (say a work workspace on this computer and a personal
workspace reached over the internet), the tools, descriptions and instructions on both are the same. A label
lets each server say which workspace it is: in its instructions, in discover, in every Core write answer and
in every refusal.

The label and server name are configuration chosen by whoever starts the server, never by a caller or a
token. The label is written into the instructions an agent reads, so it is limited to one short word of
letters, digits, hyphens and underscores: no spaces, punctuation or line breaks, so it can't carry a sentence.
With no label, nothing changes: the instructions, discover and every answer are exactly as without this module.

--default-workspace marks the workspace this device serves locally as where things are saved by default: the
agent saves there unless the user explicitly names another connected Gizmo workspace, and never copies content
from it into another workspace unless the user asks for that specific content. It is guidance in the server's
instructions, not enforcement: nothing stops an agent from saving elsewhere. Only local servers take it.
"""
import functools
import hashlib
from pathlib import Path
import re

DEFAULT_SERVER_NAME = "gizmo-core"
LABEL_MAX = 32
SERVER_NAME_MAX = 64
_WORD = r"[A-Za-z0-9][A-Za-z0-9_-]{0,%d}"
_LABEL = re.compile(_WORD % (LABEL_MAX - 1))
_SERVER_NAME = re.compile(_WORD % (SERVER_NAME_MAX - 1))


def check_label(value):
    """The label unchanged, or ValueError. None means no label."""
    if value is None:
        return None
    if not isinstance(value, str) or not _LABEL.fullmatch(value):
        raise ValueError(f"A workspace label is one word of at most {LABEL_MAX} letters, digits, hyphens or "
                         "underscores, starting with a letter or digit (for example Work or personal).")
    return value


def check_server_name(value):
    """The MCP server name: DEFAULT_SERVER_NAME for None, the value itself when valid, otherwise ValueError."""
    if value is None:
        return DEFAULT_SERVER_NAME
    if not isinstance(value, str) or not _SERVER_NAME.fullmatch(value):
        raise ValueError(f"A server name is at most {SERVER_NAME_MAX} letters, digits, hyphens or underscores, "
                         "starting with a letter or digit (for example gizmo-work).")
    return value


def workspace_id(root):
    """The same short ID the call log and start events use for this workspace (gateway.workspace_id)."""
    return hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:12]


def check_default(value):
    """--default-workspace: a plain boolean, off unless set."""
    if not isinstance(value, bool):
        raise ValueError("default_workspace is true or false.")
    return value


def _name(label):
    return "this workspace" if label is None else f"the {label} workspace"


def describe(root, label, store, default=False):
    """discover's workspace entry: who this server is, for an agent with more than one Gizmo connected."""
    entry = {"label": label, "id": workspace_id(root),
             "backend": "postgresql" if getattr(store, "is_postgres", False) else "git",
             "scope": f"Every tool on this server reads and saves only {_name(label)}."}
    if default:
        entry["default_for_device"] = True
    return entry


def instructions(root, label, default=False):
    """Sentences put before the server's instructions when a label or the default setting is set. With the
    default setting they state where things are saved; with a label alone, a stopgap asks the user."""
    who = "serves one workspace" if label is None else f"is the {label} workspace"
    text = (f"This Gizmo server {who} (workspace ID {workspace_id(root)}). Every tool on this server reads and "
            f"saves only {_name(label)}. ")
    if default:
        return text + ("It is the default workspace on this device: save here by default. If another Gizmo "
                       "workspace is also connected, save to that one only when the user explicitly names it. Never "
                       "copy content from this workspace into another one unless the user asks for that specific "
                       "content. ")
    return text + ("If another Gizmo workspace is also connected and it is unclear which one something belongs in, "
                   "ask the user instead of saving it to both. ")


def name_refusals(function, label):
    """Wrap a tool so each refusal names the workspace, keeping the exception's type and attributes."""
    if label is None:
        return function

    @functools.wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except Exception as exc:
            if exc.args and isinstance(exc.args[0], str):
                exc.args = (f"{exc.args[0]} (workspace: {label})", *exc.args[1:])
            raise
    return call
