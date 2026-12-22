"""gizmo-core quickstart: create a first workspace and print the MCP client configuration to paste.

The first-try workspace uses the Git-backed store, which needs only the `git` command: no database to
install or run. It is a private folder (0700) that opens no port and listens on nothing; the MCP client
starts Gizmo over stdio. PostgreSQL stays the recommended store for everyday use (see POSTGRES.md and
docs/QUICKSTART.md for how to move).

No prompts, and safe to run again: an existing Gizmo workspace at the path is reused unchanged, and any
other non-empty folder is refused with what to do instead.
"""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

from core_version import DESCRIPTION

MARKER = ".gizmo-workspace"
MOVE_LATER = "https://github.com/asideofkorn/gizmo/blob/main/docs/QUICKSTART.md#moving-to-postgresql"


class SetupError(Exception):
    """A problem the person (or agent) running setup can fix; the message says how."""


def default_workspace():
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return data / "gizmo" / "workspace"


def _git_env():
    from store import git_env
    return git_env()


def _git(*args, cwd=None, check=True):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=_git_env(),
                          stdin=subprocess.DEVNULL, check=check)


def _require_git():
    if not shutil.which("git"):
        raise SetupError("Gizmo's first-try store needs the `git` command, and it isn't on PATH. Install Git "
                         "(macOS: `xcode-select --install`; Debian or Ubuntu: `sudo apt install git`) and run "
                         "`gizmo-core quickstart` again.")


def _enclosing_repository(path):
    """The Git work tree that contains path (the nearest existing folder), if any."""
    probe = path
    while not probe.exists():
        probe = probe.parent
    found = _git("rev-parse", "--show-toplevel", cwd=probe, check=False)
    return Path(found.stdout.strip()).resolve() if found.returncode == 0 and found.stdout.strip() else None


def _is_workspace(path):
    if (path / "postgres.json").is_file():
        return True
    if not (path / MARKER).is_file():
        return False
    try:
        from store import Store
        Store(path)
    except (ValueError, OSError) as exc:
        raise SetupError(f"{path} has a {MARKER} marker but isn't a usable Gizmo workspace ({exc}). Choose "
                         "another folder with --workspace, or repair this one.") from exc
    return True


def _create(path):
    """Build the workspace in a private sibling folder and move it into place, so an interrupted run
    leaves either nothing or a complete workspace."""
    parent = path.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{path.name}.partial-", dir=parent))
    try:
        os.chmod(staging, 0o700)
        _git("init", "-q", str(staging))
        _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=staging)
        (staging / MARKER).write_text("Gizmo workspace created by gizmo-core quickstart\n")
        _git("add", MARKER, cwd=staging)
        # Fixed identity, no signing and no hooks: nothing from the person's Git setup can prompt or fail.
        _git("-c", "user.name=Gizmo Core", "-c", "user.email=gizmo@localhost", "-c", "commit.gpgsign=false",
             "-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-verify", "-m", "Create Gizmo workspace",
             cwd=staging)
        if path.exists():
            path.rmdir()  # only reached for an empty folder
        os.rename(staging, path)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def prepare(path):
    """Create or reuse the workspace at path. Returns 'created' or 'existing'."""
    path = path.expanduser().absolute()
    if path.exists() and not path.is_dir():
        raise SetupError(f"{path} exists and is not a folder. Pass --workspace with a new folder path.")
    if path.is_dir() and _is_workspace(path):
        if path.stat().st_uid != os.getuid():
            raise SetupError(f"{path} belongs to another user. Use a workspace folder you own.")
        os.chmod(path, 0o700)
        return "existing"
    _require_git()
    if path.is_dir() and any(path.iterdir()):
        raise SetupError(f"{path} is not empty and is not a Gizmo workspace. Pass --workspace with a new or "
                         "empty folder; quickstart never writes into other files.")
    repository = _enclosing_repository(path)
    if repository is not None:
        raise SetupError(f"{path} is inside the Git repository {repository}. Keep the workspace outside any "
                         "repository so its records are never committed or pushed with other code: pass "
                         "--workspace with a folder elsewhere, such as the default "
                         f"{default_workspace()}.")
    _create(path)
    return "created"


def _check(path):
    """Open the workspace the way the server will and run discover, so setup fails here, not in the app."""
    from core import Core
    return Core(path, writable=True).discover()["revision"]


def _command():
    sibling = Path(sys.executable).parent / "gizmo-core"
    if sibling.is_file():
        return str(sibling)
    found = shutil.which("gizmo-core")
    if found:
        return str(Path(found).absolute())
    return str(Path(sys.argv[0]).absolute())


def client_config(workspace):
    command = _command()
    args = ["--workspace", str(workspace), "--write", "serve"]
    return {"command": command, "args": args,
            "mcp_servers": {"mcpServers": {"gizmo": {"command": command, "args": args}}},
            "claude_code": "claude mcp add gizmo -- " + shlex.join([command, *args])}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gizmo-core quickstart", description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog="Run it again at any time to print the configuration again.")
    parser.add_argument("--workspace", type=Path, default=None,
                        help=f"Workspace folder outside any repository (default {default_workspace()}).")
    parser.add_argument("--json", action="store_true", help="Print one JSON object instead of instructions.")
    args = parser.parse_args(argv)
    workspace = (args.workspace or default_workspace()).expanduser().absolute()
    try:
        status = prepare(workspace)
        revision = _check(workspace)
    except SetupError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}))
            raise SystemExit(1)
        parser.exit(1, f"gizmo-core quickstart: {exc}\n")
    store = "postgresql" if (workspace / "postgres.json").is_file() else "git"
    config = client_config(workspace)
    if args.json:
        print(json.dumps({"ok": True, "workspace": str(workspace), "status": status, "store": store,
                          "revision": revision, "version": DESCRIPTION, **config}, indent=2))
        return
    verb = "Created" if status == "created" else "Using existing"
    print(f"{verb} Gizmo workspace: {workspace} ({store} store, private to you, no network port)\n")
    print("Add Gizmo to your MCP client. For apps that read an mcpServers JSON file (Claude Desktop, Cursor "
          "and others), paste:\n")
    print(json.dumps(config["mcp_servers"], indent=2))
    print("\nOr, for Claude Code, run:\n\n  " + config["claude_code"])
    print("\nRestart the app, then ask it to call `discover` and to save something you say. Ask what it "
          "knows about that and it answers with the saved source ID.")
    if store == "git":
        print(f"\nThis first-try workspace needs no database. For everyday use, move to PostgreSQL: {MOVE_LATER}")


if __name__ == "__main__":
    main()
