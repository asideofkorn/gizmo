"""Console entry points for an installed Gizmo Core release.

The release artifact ships the reviewed Core modules unchanged in ``runtime/``.
Each entry point puts that directory first on ``sys.path`` and refuses to run
if a module resolves anywhere else.
"""
import importlib
from pathlib import Path
import sys

_PACKAGE = Path(__file__).resolve().parent
# In a checkout, the Core modules sit next to this package.
RUNTIME = _PACKAGE / "runtime" if (_PACKAGE / "runtime").is_dir() else _PACKAGE.parent


def load(name):
    """Import a Core runtime module and verify it came from this installation."""
    if sys.path[:1] != [str(RUNTIME)]:
        sys.path.insert(0, str(RUNTIME))
    module = importlib.import_module(name)
    if Path(module.__file__).resolve().parent != RUNTIME:
        raise ImportError(f"Core module {name} resolved outside {RUNTIME}: {module.__file__}")
    return module


def gateway():
    """gizmo-core: stdio MCP server and CLI over the same capabilities."""
    # `gizmo-core quickstart` needs no existing workspace, so it is routed before the gateway's parser,
    # which requires --workspace.
    if sys.argv[1:2] == ["quickstart"]:
        load("quickstart").main(sys.argv[2:])
        return
    load("gateway").main()


def context():
    """gizmo-context: reference-first work context and refresh capabilities."""
    load("context_gateway").main()


def work():
    """gizmo-core-work: operator commands for local work coordination."""
    load("work_runner").main()


def seed():
    """gizmo-core-seed: preview, create and inspect a personal workspace."""
    load("workspace_seed").main()


def guidance():
    """gizmo-core-guidance: install the routing instruction in a client project."""
    load("client_guidance").main()


def watch():
    """gizmo-core-watch: alert on unexpected remote access from serve-http's audit log."""
    load("remote_watch").main()


def postgres():
    """gizmo-core-postgres: explicit local initialization, health and backup/restore."""
    load("postgres_admin").main()
