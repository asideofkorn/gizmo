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


VERSION = _version()
DESCRIPTION = f"gizmo-core {VERSION} (storage format {STORAGE_FORMAT})"
