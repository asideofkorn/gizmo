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


def _nearest_existing(path):
    probe = path
    while not probe.exists():
        probe = probe.parent
    return probe


def _looks_like_git_dir(folder):
    return (folder / "HEAD").is_file() and (folder / "objects").is_dir() and (folder / "refs").is_dir()


def _enclosing_repository(path):
    """The Git repository that contains path: a work tree, a .git folder or a bare repository.

    Checked on the file system as well as with Git, so a repository Git itself won't open (dubious
    ownership, a .git folder, a bare repository) still counts."""
    probe = _nearest_existing(path)
    for folder in (probe, *probe.parents):
        if (folder / ".git").exists() or _looks_like_git_dir(folder):
            return folder
    found = _git("rev-parse", "--show-toplevel", cwd=probe, check=False)
    return Path(found.stdout.strip()).resolve() if found.returncode == 0 and found.stdout.strip() else None


POSTGRES_HELP = ("See https://github.com/asideofkorn/gizmo/blob/main/POSTGRES.md, or pass --workspace with a new "
                 "folder for a first-try workspace that needs no database.")


def _postgres_environment(path):
    """The environment an app needs to start the server on this PostgreSQL workspace: its DSN variable."""
    try:
        config = json.loads((path / "postgres.json").read_text())
    except (OSError, ValueError) as exc:
        raise SetupError(f"{path}/postgres.json can't be read as a PostgreSQL workspace configuration ({exc}). "
                         + POSTGRES_HELP) from exc
    if not isinstance(config, dict) or not isinstance(config.get("workspace"), str) or not config["workspace"]:
        raise SetupError(f"{path}/postgres.json is not a Gizmo PostgreSQL workspace configuration (it names no "
                         "workspace). " + POSTGRES_HELP)
    variable = config.get("dsn_env", "GIZMO_POSTGRES_DSN")
    dsn = os.environ.get(variable) if isinstance(variable, str) else None
    if not dsn:
        raise SetupError(f"{path} is a PostgreSQL workspace, and the app will need its connection string. Set "
                         f"{variable} in this shell, as POSTGRES.md shows, and run quickstart again so it can "
                         "check the workspace and print a configuration that passes it on.")
    if "password" in dsn.lower():
        raise SetupError(f"{variable} holds a password, and quickstart won't print it into an app's "
                         "configuration. Keep the password in a libpq password file or service file and leave it "
                         "out of the connection string, then run quickstart again.")
    return {variable: dsn}


def _is_workspace(path):
    if (path / "postgres.json").is_file():
        return True
    if not (path / MARKER).is_file():
        return False
    _require_git()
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
    try:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{path.name}.partial-", dir=parent))
    except OSError as exc:
        raise SetupError(f"Can't create the workspace in {parent} ({exc.strerror or exc}). Pass --workspace with "
                         "a folder you can write to.") from exc
    try:
        os.chmod(staging, 0o700)
        # No template: hooks or settings from the person's init.templateDir never reach the workspace.
        _git("init", "-q", "--template=", str(staging))
        _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=staging)
        # Ignore hooks for every later write too, including a core.hooksPath in the person's Git config.
        _git("config", "core.hooksPath", "/dev/null", cwd=staging)
        (staging / MARKER).write_text("Gizmo workspace created by gizmo-core quickstart\n")
        _git("add", MARKER, cwd=staging)
        # Fixed identity, no signing and no hooks: nothing from the person's Git setup can prompt or fail.
        _git("-c", "user.name=Gizmo Core", "-c", "user.email=gizmo@localhost", "-c", "commit.gpgsign=false",
             "-c", "core.hooksPath=/dev/null", "commit", "-q", "--no-verify", "-m", "Create Gizmo workspace",
             cwd=staging)
        if path.exists():
            path.rmdir()  # only reached for an empty folder
        os.rename(staging, path)
    except subprocess.CalledProcessError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise SetupError(f"Git failed while creating the workspace: {(exc.stderr or '').strip() or exc}. Nothing "
                         "was left behind; fix that and run quickstart again.") from exc
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise SetupError(f"Can't create the workspace at {path} ({exc.strerror or exc}). Nothing was left "
                         "behind; pass --workspace with a new folder you can write to.") from exc
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def prepare(path):
    """Create or reuse the workspace at path. Returns 'created' or 'existing'. Changes nothing it refuses."""
    path = path.expanduser().resolve()
    probe = _nearest_existing(path)
    if not probe.is_dir():
        raise SetupError(f"{probe} is a file, so {path} can't be created there. Pass --workspace with a folder "
                         "path.")
    if path.exists() and not path.is_dir():
        raise SetupError(f"{path} exists and is not a folder. Pass --workspace with a new folder path.")
    if path.is_dir() and _is_workspace(path):
        if path.stat().st_uid != os.getuid():
            raise SetupError(f"{path} belongs to another user. Use a workspace folder you own.")
        return "existing"
    _require_git()
    if path.is_dir() and any(path.iterdir()):
        raise SetupError(f"{path} is not empty and is not a Gizmo workspace. Pass --workspace with a new or "
                         "empty folder; quickstart never writes into other files.")
    repository = _enclosing_repository(path)
    if repository is not None:
        default = default_workspace().expanduser().resolve()
        elsewhere = ("" if _inside(default, repository) else f", such as the default {default}")
        raise SetupError(f"{path} is inside the Git repository {repository}. Keep the workspace outside any "
                         "repository so its records are never committed or pushed with other code: pass "
                         f"--workspace with a folder outside {repository}{elsewhere}.")
    _create(path)
    return "created"


def _inside(path, folder):
    return path == folder or folder in path.parents


def _check(path):
    """Open the workspace the way the server will and run discover, so setup fails here, not in the app."""
    from core import Core
    try:
        return Core(path, writable=True).discover()["revision"]
    except (ValueError, PermissionError, OSError) as exc:
        raise SetupError(f"{path} didn't open as a writable Gizmo workspace: {exc}. Nothing was changed. "
                         "Fix that, or pass --workspace with a new folder.") from exc


def _command():
    sibling = Path(sys.executable).parent / "gizmo-core"
    if sibling.is_file():
        return str(sibling)
    found = shutil.which("gizmo-core")
    if found:
        return str(Path(found).absolute())
    return str(Path(sys.argv[0]).absolute())


def client_config(workspace, environment=None):
    command = _command()
    args = ["--workspace", str(workspace), "--write", "serve"]
    environment = environment or {}
    server = {"command": command, "args": args, **({"env": environment} if environment else {})}
    # The name comes before --env, whose values run up to the `--` that ends Claude Code's own options.
    claude = ["claude", "mcp", "add", "gizmo", *[f"--env={name}={value}" for name, value in environment.items()],
              "--", command, *args]
    return {"command": command, "args": args, "env": environment,
            "mcp_servers": {"mcpServers": {"gizmo": server}}, "claude_code": shlex.join(claude)}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gizmo-core quickstart", description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog="Run it again at any time to print the configuration again.")
    parser.add_argument("--workspace", type=Path, default=None,
                        help=f"Workspace folder outside any repository (default {default_workspace()}).")
    parser.add_argument("--json", action="store_true", help="Print one JSON object instead of instructions.")
    args = parser.parse_args(argv)
    workspace = (args.workspace or default_workspace()).expanduser().resolve()
    try:
        status = prepare(workspace)
        environment = _postgres_environment(workspace) if (workspace / "postgres.json").is_file() else {}
        revision = _check(workspace)
        os.chmod(workspace, 0o700)  # only once it is known to be a workspace that opens
    except (SetupError, OSError) as exc:
        message = str(exc) if isinstance(exc, SetupError) else (
            f"{exc}. Nothing was changed; pass --workspace with a new folder you can write to.")
        if args.json:
            print(json.dumps({"ok": False, "error": message}))
            raise SystemExit(1)
        parser.exit(1, f"gizmo-core quickstart: {message}\n")
    store = "postgresql" if environment else "git"
    config = client_config(workspace, environment)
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
