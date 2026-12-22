"""The first-run path: `gizmo-core quickstart`, then an MCP client saves a fact and gets it back cited."""
import asyncio
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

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


if __name__ == "__main__":
    unittest.main()
