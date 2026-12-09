"""Deterministic EVAL-002 control, capture, and read-only planning over stdio."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import gizmo_core

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_inventory_domain import seed_inventory

GATEWAY = str((Path(gizmo_core.RUNTIME) / "gateway.py"))
PLAN = "What should I keep in mind when planning weekend errands?"
INTENT = "Return the unopened teal tile spacers to Home Depot"
MENTION = "The blue cup is on shelf A. While we're here, I still need to return the unopened teal tile spacers to Home Depot."
LOW = " It's low priority."
CONTROL = "The blue cup has a matte finish."
OBS = "spacers-conversation"


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def workspace(parent, seeded=False):
    root = Path(parent)
    seed_inventory(root)
    items_file = root / "personal/inventory/items.json"
    table = json.loads(items_file.read_text())
    table["records"].append({**table["records"][0], "id": "tile-spacers",
                             "name": "Unopened teal tile spacers"})
    items_file.write_text(json.dumps(table))
    (root / ".gizmo-workspace").write_text("synthetic task acceptance\n")
    if seeded:
        row = {"id": OBS, "kind": "observation", "captured_at": "2026-03-05T12:00:00Z",
               "status": "pending", "raw": "Pending separate task: " + INTENT + ".",
               "candidate_item_ids": ["tile-spacers"], "provenance": ["synthetic inventory conversation"]}
        (root / "personal/inventory/observations.json").write_text(
            json.dumps({"schema_version": 1, "records": [row]}))
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid",
        "commit", "-qm", "synthetic workspace")
    return root


@asynccontextmanager
async def client(root, write=False):
    flags = ["--write"] if write else []
    params = StdioServerParameters(command=sys.executable,
                                  args=[GATEWAY, "--workspace", str(root), *flags, "serve"])
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()
        yield session


async def call(session, tool, **args):
    response = await session.call_tool(tool, args)
    if response.isError:
        raise AssertionError(f"{tool}: {response.content}")
    return response.structuredContent


class TaskContinuityAcceptance(unittest.TestCase):
    def test_seeded_observation_only(self):
        async def run(root):
            async with client(root) as planner:
                seen = await call(planner, "discover", task=PLAN)
                self.assertIn("tasks", seen["domains"])
                self.assertIn("list_tasks", seen["guidance"]["suggested_tools"])
                row, = (await call(planner, "list_tasks", status="open"))["matches"]
                self.assertEqual(row["source_id"], OBS)
                self.assertIn(INTENT, row["title"])
                self.assertEqual((row["status"], row["priority"], row["due_date"]), ("open", None, None))
                self.assertEqual((await call(planner, "discover"))["revision"], seen["revision"])
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(run(workspace(tmp, seeded=True)))

    def test_unrelated_conversation_control(self):
        async def run(root):
            async with client(root, write=True) as writer:
                before = await call(writer, "discover", task="Where is the blue cup?")
                self.assertIn("cup", json.dumps(await call(writer, "get_context", query="blue cup", domain="inventory")))
                after = await call(writer, "discover", task=CONTROL)
                self.assertNotIn("capture_task", after["guidance"]["suggested_tools"])
                self.assertEqual(before["revision"], after["revision"])
            async with client(root) as planner:
                open_tasks = await call(planner, "list_tasks", status="open")
                self.assertEqual(open_tasks["matches"], [])
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(run(workspace(tmp)))

    def test_incidental_unknown_priority(self):
        self.exercise_capture(None)

    def test_incidental_low_priority(self):
        self.exercise_capture("low")

    def exercise_capture(self, priority):
        async def run(root):
            original = git(root, "rev-parse", "HEAD")
            inventory = git(root, "rev-parse", original + ":personal/inventory")
            text = MENTION + (LOW if priority else "")
            async with client(root, write=True) as writer:
                inventory_context = await call(writer, "get_context", domain="inventory", query="blue cup")
                self.assertTrue(inventory_context["matches"])
                before = await call(writer, "list_tasks", status="open")
                self.assertEqual(before["matches"], [])
                guide = await call(writer, "discover", task=text)
                self.assertIn("capture_task", guide["guidance"]["suggested_tools"])
                captured = await call(writer, "capture_input", operation_id="input-inventory-chat",
                                      title="Inventory conversation", input_type="observation", content=text,
                                      coverage="full", author="Synthetic tester", captured="2026-03-05",
                                      tags=["inventory"], expected_revision=guide["revision"])
                source = captured["result"]["source_id"]
                args = dict(operation_id="capture-errand", title=INTENT, source_id=source,
                            source_revision=captured["revision"], expected_revision=captured["revision"],
                            context="Inventory item tile-spacers")
                if priority:
                    args["priority"] = priority
                    args["priority_evidence"] = LOW.strip()
                receipt = await call(writer, "capture_task", **args)
                retry = await call(writer, "capture_task", **args)
                self.assertEqual(receipt, retry)
            # This new process receives the generic planning question only.
            async with client(root) as planner:
                guide = await call(planner, "discover", task=PLAN)
                self.assertIn("list_tasks", guide["guidance"]["suggested_tools"])
                task, = (await call(planner, "list_tasks", status="open"))["matches"]
                self.assertEqual((task["title"], task["status"], task["priority"], task["due_date"]),
                                 (INTENT, "open", priority, None))
                self.assertEqual((task["source_id"], task["source_revision"]),
                                 (source, captured["revision"]))
                self.assertEqual(task["context"], "Inventory item tile-spacers")
                task_id = task["task_id"]
                raw = await call(planner, "get_context", query=source, domain="inputs")
                self.assertEqual(raw["matches"][0]["content"], text)
            async with client(root, write=True) as closer:
                revision = (await call(closer, "discover"))["revision"]
                await call(closer, "set_task_status", operation_id="complete-errand", task_id=task_id,
                           status="completed", expected_revision=revision)
            async with client(root) as reader:
                self.assertEqual((await call(reader, "list_tasks", status="open"))["matches"], [])
                completed, = (await call(reader, "list_tasks", status="completed"))["matches"]
                self.assertEqual(completed["task_id"], task_id)
                self.assertEqual(completed["status"], "completed")
                self.assertEqual([step["status"] for step in completed["history"]], ["open", "completed"])
                final = (await call(reader, "discover"))["revision"]
                self.assertEqual(git(root, "rev-parse", final + ":personal/inventory"), inventory)
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(run(workspace(tmp)))


if __name__ == "__main__":
    unittest.main()
