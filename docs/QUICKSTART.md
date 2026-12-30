# Installing and connecting Gizmo

The README's [Quick start](../README.md#quick-start) is the short path: install, run `gizmo-core quickstart`,
paste the configuration it prints. This guide has the detail behind it, other ways to install and connect,
and how to move a first-try workspace to the recommended PostgreSQL setup.

## Five minutes, start to finish

You need Python 3.12 or later and Git (check with `python3 --version` and `git --version`).

1. **Install** (about 15 seconds). Use whichever of these you have:

   ```sh
   pipx install git+https://github.com/asideofkorn/gizmo
   uv tool install git+https://github.com/asideofkorn/gizmo     # uv fetches Python 3.12 itself if you lack it
   ```

   With neither, plain Python works and needs nothing else:

   ```sh
   python3.12 -m venv ~/.local/share/gizmo/venv
   ~/.local/share/gizmo/venv/bin/pip install git+https://github.com/asideofkorn/gizmo
   ```

2. **Create a workspace** (2 seconds): `gizmo-core quickstart` (after the plain Python install:
   `~/.local/share/gizmo/venv/bin/gizmo-core quickstart`). It asks nothing.
3. **Connect one app** (about a minute). Quickstart prints the one command to run for Claude Code, and for
   other apps the JSON entry, the file it goes in (Claude Desktop's and Cursor's are named) and what to do
   if that file already has entries. Then start a new session, or quit and reopen the app.
4. **Check it** (under a minute). Tell the app a fact of your own and ask for it back; quickstart prints an
   example sentence. The answer repeats the fact and cites a saved source ID.

`tools/install_check.py` runs steps 1, 2 and 4 on Linux on every pull request and on macOS after every
merge, from the built wheel and sdist and through pipx, with an MCP client in place of the app, and fails if they take more than
five minutes. They take 10 to 20 seconds of machine time; the rest of the five minutes is yours, for
reading, pasting and restarting the app.

### If something goes wrong

| What you see | What to do |
| --- | --- |
| `pipx: command not found` | Use the `uv` line or the plain Python lines above, or install pipx (`brew install pipx`, `sudo apt install pipx`). |
| `requires a different Python` or `No matching distribution` from pip | Your Python is older than 3.12 (macOS ships 3.9 as `python3`). Install 3.12 (`brew install python@3.12`, `sudo apt install python3.12-venv`) or use `uv`, which fetches it. |
| `externally-managed-environment` from pip | You ran `pip install` outside a virtual environment. Use pipx, `uv` or the plain Python lines above. |
| `gizmo-core: command not found` after installing | The folder pipx or `uv` installs into is not on `PATH`. Run `pipx ensurepath` or `uv tool update-shell` and open a new terminal, or run `~/.local/bin/gizmo-core quickstart`. |
| `needs the git command` | Install Git (`xcode-select --install`, `sudo apt install git`) and run quickstart again. |
| `... is inside the Git repository ...` or another refusal of the folder | Quickstart changed nothing. Pass `--workspace` with a new folder outside any repository, or use the default. |
| The app shows no Gizmo tools | Quit the app fully and reopen it (closing the window is not enough for Claude Desktop). Check the JSON file still parses and that `"gizmo"` is inside `"mcpServers"`. In Claude Code, `claude mcp list` should show `gizmo` as connected. |
| Gizmo appears in one Claude Code project only | It was added with the default `local` scope. Run the command quickstart prints, which uses `--scope user`. |
| You lost the configuration | Run `gizmo-core quickstart` again; it reuses the workspace and prints the configuration again. |

## Install

Gizmo needs Python 3.12 or later and Git. Besides the commands above:

```sh
python3.12 -m pip install git+https://github.com/asideofkorn/gizmo     # into an environment you manage
pipx install git+https://github.com/asideofkorn/gizmo@v0.9.0           # a tagged release, once one is published
```

A published release also has a wheel and an sdist attached on its GitHub release page; `pipx install` or
`pip install` takes the path or URL of either file.

From a checkout, for development or to run the macOS services in `ops/`:

```sh
git clone https://github.com/asideofkorn/gizmo && cd gizmo
python3.12 -m venv .venv
.venv/bin/python -m pip install '.[postgres]'
```

The PostgreSQL driver is optional. Add it to a pipx install with
`pipx install --force 'gizmo-core[postgres] @ git+https://github.com/asideofkorn/gizmo'`.

## What `gizmo-core quickstart` does

```sh
gizmo-core quickstart [--workspace PATH] [--json] [--label LABEL] [--default-workspace]
```

1. Picks the workspace folder: `--workspace`, or `$XDG_DATA_HOME/gizmo/workspace` (by default
   `~/.local/share/gizmo/workspace`).
2. If that folder is already a Gizmo workspace, it reuses it without changing its files or permissions
   (if the folder is readable by others, the output says so and how to make it private). For a PostgreSQL
   workspace (`postgres.json`), the variable its `dsn_env` names (by default `GIZMO_POSTGRES_DSN`) must be
   set in the shell, and the workspace needs the PostgreSQL driver (the `[postgres]` extra, see
   [Install](#install)). Quickstart never prints the connection string itself, so whatever it holds stays
   out of the output: the JSON configuration has `env` with a placeholder,
   `"GIZMO_POSTGRES_DSN": "<the value of GIZMO_POSTGRES_DSN in your shell>"`, to replace with the value,
   and the Claude Code command passes `--env=GIZMO_POSTGRES_DSN="$GIZMO_POSTGRES_DSN"`, which your shell
   fills in when you run it there. Only that one variable reaches the app, so a password in `PGPASSWORD`
   doesn't; the output notes this when `PGPASSWORD` is set. A libpq password or service file keeps the
   password out of the connection string altogether. Otherwise it
   refuses a folder that isn't empty, a path that isn't a folder, and any path inside a Git repository (a
   work tree, a `.git` folder or a bare repository), so workspace records can't end up committed or pushed
   with other code.
3. Creates the workspace: an owner-only (0700) dedicated Git repository holding only a `.gizmo-workspace`
   marker, built in a hidden sibling folder and moved into place, so the workspace folder appears only once
   it is complete; a failed run removes the staging folder. Every Git command in setup reads no global or
   system Git config and copies no template, so the person's hooks, identity, signing, fsmonitor and
   filters play no part. The workspace's own config sets `core.hooksPath` to `/dev/null` and
   `core.fsmonitor` to `false`, so the person's hooks and fsmonitor don't run on later saves either.
4. Opens the workspace the way the server will and runs `discover`, so problems show up now rather than
   in the app.
5. Prints the client configuration (below), the file each named app keeps it in, and a sentence to say in
   the app to check the connection. With `--json` it prints one object instead: `ok`, `workspace`,
   `status` (`created` or `existing`), `store`, `revision`, `version`, `command`, `args`, `env`,
   `mcp_servers`, `claude_code`, `config_files` (where the named apps keep their `mcpServers` JSON on this
   system), `first_prompt` (an example sentence to check the connection with) and `notes` (a list of things to
   act on, such as replacing a placeholder; usually empty). On failure it exits 1 with `{"ok": false, "error": ...}`, and the error
   says what to do. A refused folder is left as it was.

It never prompts and is safe to run again; run it any time to print the configuration again.

### Why the first-try workspace uses the Git-backed store

A first try should not need a database server. The Git-backed store needs only the `git` command, keeps
everything in one private folder, opens no network port and listens on nothing: the MCP client starts
Gizmo over stdio. It supports every tool, evolution included. PostgreSQL is still recommended for everyday
use: it has consistent backups and restores (`gizmo-core-postgres backup`), scopes every row to its
workspace, and is the store the shared server, the macOS services in `ops/` and the deploy tooling are set
up for.

## Connect a client

**One app.** The app starts its own server over stdio. This is what `quickstart` prints:

```json
{
  "mcpServers": {
    "gizmo": {
      "command": "/absolute/path/to/gizmo-core",
      "args": ["--workspace", "/absolute/path/to/workspace", "--write", "serve"]
    }
  }
}
```

For Claude Code: `claude mcp add --scope user gizmo -- /absolute/path/to/gizmo-core --workspace /absolute/path/to/workspace --write serve`.
`--scope user` makes Gizmo available in every project on the machine; without it Claude Code adds the
server only to the project folder the command was run in.
`--write` lets the agent save; without it the connection is read-only. See the README for the other
[permission levels](../README.md#what-it-does).

**Several apps sharing one server.** Recommended once more than one app uses the same workspace. Run one
server on a Unix socket inside an owner-only (0700) folder, and have each app launch the small
standard-library relay, `gizmo_relay.py`, which ships in the installed package's `gizmo_core/runtime/`
folder. Copy it to a path that stays the same across upgrades:

```sh
gizmo-core --workspace /absolute/path/to/workspace --write --apply serve-socket --socket "$HOME/.gizmo/run/core.sock"
python3 /absolute/path/to/gizmo_relay.py --socket "$HOME/.gizmo/run/core.sock"   # what each app launches
```

The relay reconnects after a server restart and replays the app's handshake, so a deploy doesn't need
app restarts. If the new server offers other tools, the relay tells the app to list them again. See
[POSTGRES.md](../POSTGRES.md#shared-local-server).

**Two workspaces in one app.** Run `gizmo-core quickstart --label Work` (one word) and the entry, the server name and the server's instructions name that workspace, so it can sit next to another Gizmo workspace in the same app. See [TWO-WORKSPACES.md](TWO-WORKSPACES.md).

Start a session by asking the agent to call `discover`. The server's instructions tell agents how to save,
cite and correct.

## Moving to PostgreSQL

1. Install PostgreSQL 17 and the driver (see [Install](#install)), then create a private local cluster and
   a PostgreSQL workspace by following [POSTGRES.md](../POSTGRES.md). The cluster listens only on a Unix
   socket in an owner-only folder; `local-postgres.sh` is in the repository, not in the installed package,
   so clone it for this step.
2. Check the new workspace: `gizmo-core --workspace NEW call get_backend_identity` reports
   `"backend": "postgresql"`.
3. With the connection variable set in the shell, run `gizmo-core quickstart --workspace NEW` to check the
   workspace and print the configuration, then update each app (replacing the connection string
   placeholder with its value) and restart it.

There is no importer from a Git workspace to PostgreSQL yet, so records saved in the first-try workspace
stay there. It keeps working and stays readable: connect it read-only (leave out `--write`) to look things
up, or ask an agent to save what you still need into the new workspace again.
