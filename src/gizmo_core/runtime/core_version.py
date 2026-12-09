"""Identify the running Core: a release artifact's build stamp, else the checkout's declared version."""
import json
from pathlib import Path

from store import STORAGE_FORMAT

_HERE = Path(__file__).resolve().parent


def _version():
    stamp = _HERE / "BUILD.json"
    if stamp.is_file():
        return json.loads(stamp.read_text())["version"]
    return (_HERE / "VERSION").read_text().strip() + "+checkout"


def _build():
    stamp = _HERE / "BUILD.json"
    data = json.loads(stamp.read_text()) if stamp.is_file() else {}
    commit = data.get("source_commit")
    label = VERSION + (f"+{commit}" if commit else "") + ("-dirty" if data.get("source_dirty") else "")
    return {"version": VERSION, "source_commit": commit, "label": label}


VERSION = _version()
BUILD = _build()
DESCRIPTION = f"gizmo-core {VERSION} (storage format {STORAGE_FORMAT})"
