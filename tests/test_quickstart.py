"""The first-run path: `gizmo-core quickstart`, then an MCP client saves a fact and gets it back cited."""
import asyncio
from contextlib import redirect_stdout
import io
import json
import os
import re
import shlex
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from uuid import uuid4

import gizmo_core
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# The console script installed next to this interpreter, as a person would run it.
GIZMO_CORE = str(Path(sys.executable).parent / "gizmo-core")


def first_run_environment(home):
    """A fresh account: empty home folder and no Git identity or settings, so nothing can prompt."""
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "XDG_"))}
    env.update(HOME=str(home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIZMO_CALL_LOG="off")
    return env


def quickstart(env, *args):
    return subprocess.run([GIZMO_CORE, "quickstart", "--json", *args], capture_output=True, text=True, env=env,
                          stdin=subprocess.DEVNULL, timeout=120)


def save_and_cite(command, args, env):
    """discover, capture_input, then get_context returns the input with its source ID."""
    async def run():
        params = StdioServerParameters(command=command, args=args, env=env)
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            found = await session.call_tool("discover", {"task": "Save what the user just said"})
            assert not found.isError, found.content
            saved = await session.call_tool("capture_input", {
                "operation_id": "op-first-run-1", "title": "Fictional bike note", "input_type": "observation",
                "content": "My bike is a green tandem called Juniper.", "coverage": "full",
                "author": "Synthetic User", "captured": "2026-12-01", "tags": ["synthetic"],
                "expected_revision": found.structuredContent["revision"]})
            assert not saved.isError, saved.content
            source_id = saved.structuredContent["result"]["source_id"]
            context = await session.call_tool("get_context", {"query": "tandem Juniper"})
            assert not context.isError, context.content
            return source_id, context.structuredContent
    return asyncio.run(run())


class QuickstartTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = first_run_environment(self.home)

    def test_first_run_saves_and_cites_a_fact(self):
        workspace = self.root / "data" / "gizmo"
        done = quickstart(self.env, "--workspace", str(workspace))
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual((report["ok"], report["status"], report["store"]), (True, "created", "git"))
        self.assertEqual(stat.S_IMODE(workspace.stat().st_mode), 0o700)
        server = report["mcp_servers"]["mcpServers"]["gizmo"]
        self.assertEqual(server["args"], ["--workspace", str(workspace), "--write", "serve"])
        self.assertTrue(report["claude_code"].startswith("claude mcp add gizmo -- "))
        self.assertEqual(list(self.root.joinpath("data").iterdir()), [workspace])  # no staging leftovers

        source_id, context = save_and_cite(server["command"], server["args"], self.env)
        cited = [match for match in context["matches"] if match.get("source_id") == source_id]
        self.assertEqual(len(cited), 1, context)
        self.assertIn("green tandem", json.dumps(cited[0]))

        # Safe to run again: the workspace and what it holds are reused unchanged.
        again = quickstart(self.env, "--workspace", str(workspace))
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout)["status"], "existing")
        self.assertEqual(json.loads(again.stdout)["mcp_servers"], report["mcp_servers"])
        self.assertEqual(save_and_cite(server["command"], server["args"], self.env)[0], source_id)

    def test_default_workspace_is_in_the_home_data_folder(self):
        done = quickstart(self.env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["workspace"], str(self.home / ".local/share/gizmo/workspace"))

    def test_human_output_names_the_config_and_the_way_to_postgresql(self):
        done = subprocess.run([GIZMO_CORE, "quickstart", "--workspace", str(self.root / "ws")], capture_output=True,
                              text=True, env=self.env, stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('"mcpServers"', done.stdout)
        self.assertIn("claude mcp add gizmo", done.stdout)
        self.assertIn("docs/QUICKSTART.md#moving-to-postgresql", done.stdout)

    def test_refuses_folders_it_must_not_write_into(self):
        occupied = self.root / "occupied"
        occupied.mkdir()
        (occupied / "notes.txt").write_text("not a workspace\n")
        refused = quickstart(self.env, "--workspace", str(occupied))
        self.assertEqual(refused.returncode, 1)
        self.assertIn("not empty", json.loads(refused.stdout)["error"])
        self.assertEqual([p.name for p in occupied.iterdir()], ["notes.txt"])

        repository = self.root / "project"
        subprocess.run(["git", "init", "-q", str(repository)], check=True, env=self.env)
        inside = repository / "memory"
        refused = quickstart(self.env, "--workspace", str(inside))
        self.assertEqual(refused.returncode, 1)
        self.assertIn("inside the Git repository", json.loads(refused.stdout)["error"])
        self.assertFalse(inside.exists())

        human = subprocess.run([GIZMO_CORE, "quickstart", "--workspace", str(occupied)], capture_output=True,
                               text=True, env=self.env, stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(human.returncode, 1)
        self.assertIn("Pass --workspace with a new or empty folder", human.stderr)

    def test_reuses_an_empty_folder(self):
        empty = self.root / "empty"
        empty.mkdir(mode=0o755)
        done = quickstart(self.env, "--workspace", str(empty))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(stat.S_IMODE(empty.stat().st_mode), 0o700)
        self.assertTrue((empty / ".gizmo-workspace").is_file())


    def refusal(self, *args, env=None):
        done = quickstart(env or self.env, *args)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        return json.loads(done.stdout)["error"]

    def test_a_folder_with_an_unusable_postgres_config_is_refused_unchanged(self):
        folder = self.root / "pg"
        folder.mkdir(mode=0o755)
        os.chmod(folder, 0o755)
        (folder / "postgres.json").write_text("{}")
        (folder / "other.txt").write_text("fictional\n")
        self.assertIn("names no workspace", self.refusal("--workspace", str(folder)))
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o755)

        (folder / "postgres.json").write_text(json.dumps({"workspace": "synthetic", "dsn_env": "QS_FICTIONAL_DSN"}))
        error = self.refusal("--workspace", str(folder))
        self.assertIn("Set QS_FICTIONAL_DSN in this shell", error)
        error = self.refusal("--workspace", str(folder),
                             env={**self.env, "QS_FICTIONAL_DSN": "host=/nowhere dbname=x password=fictional"})
        self.assertIn("won't print it", error)
        self.assertNotIn("password=fictional", error)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o755)

    @unittest.skipUnless(os.environ.get("GIZMO_TEST_PG_DSN"), "needs GIZMO_TEST_PG_DSN")
    def test_an_existing_postgres_workspace_gets_its_connection_variable(self):
        # The password, if any, travels in PGPASSWORD as libpq reads it, never in the printed configuration.
        dsn = re.sub(r"\s*password=\S+", "", os.environ["GIZMO_TEST_PG_DSN"])
        env = {**self.env, "QS_TEST_DSN": dsn}
        root = self.root / "pg-workspace"
        made = subprocess.run([str(Path(GIZMO_CORE).with_name("gizmo-core-postgres")), "--root", str(root), "init",
                               "synthetic-" + uuid4().hex, "--dsn-env", "QS_TEST_DSN"],
                              capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(made.returncode, 0, made.stderr)
        done = quickstart(env, "--workspace", str(root))
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual((report["status"], report["store"]), ("existing", "postgresql"))
        server = report["mcp_servers"]["mcpServers"]["gizmo"]
        self.assertEqual(server["env"], {"QS_TEST_DSN": dsn})
        self.assertEqual(shlex.split(report["claude_code"])[3:5], ["gizmo", f"--env=QS_TEST_DSN={dsn}"])
        app_env = {k: v for k, v in self.env.items() if k != "QS_TEST_DSN"} | server["env"]
        source_id, context = save_and_cite(server["command"], server["args"], app_env)
        self.assertIn(source_id, [match.get("source_id") for match in context["matches"]])

    def test_odd_paths_get_a_json_refusal_not_a_traceback(self):
        target = self.root / "real"
        target.mkdir()
        link = self.root / "link"
        link.symlink_to(target)
        done = quickstart(self.env, "--workspace", str(link))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((target / ".gizmo-workspace").is_file())

        (self.root / "file").write_text("fictional\n")
        self.assertIn("is a file", self.refusal("--workspace", str(self.root / "file" / "ws")))
        if os.getuid() != 0:
            locked = self.root / "locked"
            locked.mkdir()
            os.chmod(locked, 0o500)
            self.addCleanup(os.chmod, locked, 0o700)
            self.assertIn("you can write to", self.refusal("--workspace", str(locked / "ws")))
            self.assertEqual(list(locked.iterdir()), [])

    def test_git_folders_and_bare_repositories_count_as_repositories(self):
        project = self.root / "project"
        subprocess.run(["git", "init", "-q", str(project)], check=True, env=self.env)
        bare = self.root / "bare.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, env=self.env)
        for inside in (project / ".git" / "memory", bare / "memory"):
            self.assertIn("inside the Git repository", self.refusal("--workspace", str(inside)))
            self.assertFalse(inside.exists())

    def test_nothing_from_the_persons_git_config_runs_during_setup_or_later_saves(self):
        # Hooks (global and system core.hooksPath, template), signing, fsmonitor and a filter driver, all
        # set before setup. Each logs and fails, so it would abort setup or a save if Git ran it.
        log = self.root / "git-config.log"
        hooks = self.root / "global-hooks"
        template = self.root / "template"
        for folder in (hooks, template / "hooks"):
            folder.mkdir(parents=True)
            for name in ("reference-transaction", "pre-commit", "commit-msg", "post-commit", "post-index-change"):
                hook = folder / name
                hook.write_text(f"#!/bin/sh\necho {folder.parent.name}/{name} >> '{log}'\nexit 1\n")
                hook.chmod(0o755)
        for name in ("fake-gpg", "fake-fsmonitor", "fake-filter"):
            script = self.root / name
            script.write_text(f"#!/bin/sh\necho {name} >> '{log}'\nexit 1\n")
            script.chmod(0o755)
        attributes = self.root / "attributes"
        attributes.write_text("* filter=fictional\n")
        config = self.root / "gitconfig"
        config.write_text(f"[init]\n\ttemplateDir = {template}\n[core]\n\thooksPath = {hooks}\n"
                          f"\tfsmonitor = {self.root / 'fake-fsmonitor'}\n\tattributesFile = {attributes}\n"
                          f"[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = {self.root / 'fake-gpg'}\n"
                          f"[filter \"fictional\"]\n\tclean = {self.root / 'fake-filter'}\n"
                          f"\tsmudge = {self.root / 'fake-filter'}\n\trequired = true\n")
        env = {key: value for key, value in self.env.items() if key != "GIT_CONFIG_NOSYSTEM"}
        for global_config, system_config in ((config, os.devnull), (os.devnull, config)):
            with self.subTest(global_config=str(global_config), system_config=str(system_config)):
                env.update(GIT_CONFIG_GLOBAL=str(global_config), GIT_CONFIG_SYSTEM=str(system_config))
                workspace = self.root / f"ws-{uuid4().hex}"
                log.unlink(missing_ok=True)
                done = quickstart(env, "--workspace", str(workspace))
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertFalse(log.exists(), log.read_text() if log.exists() else "")
                self.assertEqual(list((workspace / ".git").glob("hooks/*")), [])
                server = json.loads(done.stdout)["mcp_servers"]["mcpServers"]["gizmo"]
                save_and_cite(server["command"], server["args"], env)  # a later write, through the store
                self.assertFalse(log.exists(), log.read_text() if log.exists() else "")

    def test_a_failed_setup_leaves_nothing_behind(self):
        quickstart_module = gizmo_core.load("quickstart")
        real_git = quickstart_module._git

        def failing_commit(*args, **kwargs):
            if "commit" in args:
                raise subprocess.CalledProcessError(1, ["git", *args], stderr="fictional failure")
            return real_git(*args, **kwargs)

        parent = self.root / "parent"
        workspace = parent / "ws"
        with mock.patch.object(quickstart_module, "_git", failing_commit), \
                mock.patch.dict(os.environ, self.env, clear=True):
            with self.assertRaisesRegex(quickstart_module.SetupError, "Nothing was left behind"):
                quickstart_module.prepare(workspace)
        self.assertEqual(list(parent.iterdir()), [])

    def test_an_existing_workspace_is_reused_without_any_change(self):
        workspace = self.root / "ws"
        self.assertEqual(quickstart(self.env, "--workspace", str(workspace)).returncode, 0)
        os.chmod(workspace, 0o750)

        def snapshot():
            entries = {}
            for path in [workspace, *sorted(workspace.rglob("*"))]:
                info = path.lstat()
                entries[str(path.relative_to(workspace))] = (
                    stat.S_IMODE(info.st_mode), info.st_mtime_ns, info.st_size,
                    path.read_bytes() if path.is_file() and not path.is_symlink() else None)
            return entries

        before = snapshot()
        again = quickstart(self.env, "--workspace", str(workspace))
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout)["status"], "existing")
        self.assertIn("chmod 700", " ".join(json.loads(again.stdout)["notes"]))
        human = subprocess.run([GIZMO_CORE, "quickstart", "--workspace", str(workspace)], capture_output=True,
                               text=True, env=self.env, stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertNotIn("private to you", human.stdout)
        self.assertIn("readable by others (mode 750)", human.stdout)
        self.assertEqual(snapshot(), before)

    def run_in_process(self, folder, dsn, extra_env=None):
        """quickstart's main() on a PostgreSQL folder, with the database check stubbed (no server needed)."""
        quickstart_module = gizmo_core.load("quickstart")
        env = {**self.env, "QS_FICTIONAL_DSN": dsn, **(extra_env or {})}
        out = io.StringIO()
        with mock.patch.object(quickstart_module, "_check", return_value="fictional-revision"), \
                mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out):
            try:
                quickstart_module.main(["--json", "--workspace", str(folder)])
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue()

    def test_connection_strings_are_parsed_for_secrets(self):
        folder = self.root / "pg"
        folder.mkdir()
        os.chmod(folder, 0o755)
        (folder / "postgres.json").write_text(json.dumps({"workspace": "synthetic", "dsn_env": "QS_FICTIONAL_DSN"}))
        secret = "fictional-s3cret"
        refused = [f"postgresql://gizmo:{secret}@localhost/x", f"postgres://gizmo:{secret}@h1,h2/x",
                   f"postgresql://localhost/x?password={secret}", f"postgresql:///x?host=/tmp&sslpassword={secret}",
                   f"postgresql:///x?pass%77ord={secret}", f"host=/tmp password = '{secret} x'",
                   f"host=/tmp sslpassword={secret}", f"PASSWORD={secret}", secret, f"host=/tmp {secret}"]
        for dsn in refused:
            with self.subTest(dsn=dsn):
                code, out = self.run_in_process(folder, dsn)
                self.assertEqual(code, 1, out)
                self.assertFalse(json.loads(out)["ok"])
                self.assertNotIn(secret, out)
        accepted = ["host=/tmp dbname=passwords", "host=/tmp user='password reset' dbname=x",
                    "postgresql:///passwords?host=/tmp", "postgresql://gizmo@localhost/x", "service=fictional",
                    "postgresql://gizmo:@localhost/x"]
        for dsn in accepted:
            with self.subTest(dsn=dsn):
                code, out = self.run_in_process(folder, dsn)
                self.assertEqual(code, 0, out)
                report = json.loads(out)
                self.assertEqual(report["mcp_servers"]["mcpServers"]["gizmo"]["env"], {"QS_FICTIONAL_DSN": dsn})
        # A password in PGPASSWORD is never printed; the output says the app won't get it.
        code, out = self.run_in_process(folder, "service=fictional", {"PGPASSWORD": secret})
        self.assertEqual(code, 0, out)
        self.assertNotIn(secret, out)
        self.assertIn("PGPASSWORD is set", " ".join(json.loads(out)["notes"]))
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o755)  # reused without a chmod

    def test_messages_fit_the_situation(self):
        subprocess.run(["git", "init", "-q", str(self.home)], check=True, env=self.env)
        error = self.refusal()
        self.assertIn(f"outside {self.home}", error)
        self.assertNotIn("such as the default", error)

        workspace = self.root / "ws-nogit"
        self.assertEqual(quickstart(self.env, "--workspace", str(workspace)).returncode, 0)
        error = self.refusal("--workspace", str(workspace), env={**self.env, "PATH": str(self.root / "no-bin")})
        self.assertIn("needs the `git` command", error)


if __name__ == "__main__":
    unittest.main()
