"""Exercise the public CLI and stdio transports on disposable committed data."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import gizmo_core
import evolution

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

GATEWAY = str((Path(gizmo_core.RUNTIME) / "gateway.py").resolve())
READS = {"discover", "get_context", "list_tasks", "find_tasks", "resolve_entity", "identity_questions", "get_capture_receipt", "find_input_captures", "get_image_original", "get_input_passage", "get_capture_skill", "get_upload", *evolution.READ_TOOLS}
TOOLS = READS | {"create_upload_link", "update_upload", "capture_entity", "correct_entity", "confirm_identity", "capture_file", "capture_image", "capture_task", "set_task_status", "update_task", "capture_input", "raise_input_trust", "withdraw_input",
                 "withdraw_record", "correct_record", "capture_observation", "record_decision", "record_feedback",
                 "propose_operation", "execute_operation", "report_outcome",
                 "propose_improvement", *evolution.WRITE_TOOLS, *evolution.REVIEW_TOOLS}


class GatewayTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".gizmo-workspace").write_text("test\n")
        subprocess.run(["git", "-C", str(self.root), "add", ".gizmo-workspace"], check=True)
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=Test",
                        "-c", "user.email=test@example.invalid", "commit", "-qm", "seed"], check=True)
        self.launch = [GATEWAY, "--workspace", str(self.root)]

    def cli(self, *args):
        return subprocess.run([sys.executable, *self.launch, *args], capture_output=True, text=True)

    def test_discovery_and_read_only_permissions(self):
        async def check():
            for flags, expected in (([], READS), (["--write"], TOOLS - {"execute_operation", *evolution.REVIEW_TOOLS}),
                                    (["--write", "--execute"], TOOLS)):
                params = StdioServerParameters(command=sys.executable, args=self.launch + flags + ["serve"])
                async with stdio_client(params) as streams, ClientSession(*streams) as session:
                    await session.initialize()
                    self.assertEqual({t.name for t in (await session.list_tools()).tools}, expected)
                    result = await session.call_tool("discover", {})
                    self.assertFalse(result.isError)
                    cli = self.cli(*flags, "call", "discover", "{}")
                    self.assertEqual(cli.returncode, 0, cli.stderr)
                    self.assertEqual(json.loads(cli.stdout), result.structuredContent)
                    if not flags:
                        refused = await session.call_tool("capture_observation", {})
                        self.assertTrue(refused.isError)
        asyncio.run(check())
        refused = self.cli("call", "capture_observation", "{}")
        self.assertNotEqual(refused.returncode, 0)
        self.assertFalse(refused.stdout)
        self.assertNotEqual(self.cli("--execute", "serve").returncode, 0)

    def test_cli_writer_to_read_only_stdio_reader(self):
        prior = self.cli("call", "discover")
        self.assertEqual(prior.returncode, 0, prior.stderr)
        record = {"operation_id": "op-gw1", "domain": "trial", "subject": "document queue",
                  "text": "Review pending invoices", "sources": ["external:source-01"],
                  "expected_revision": json.loads(prior.stdout)["revision"]}
        write = self.cli("--write", "call", "capture_observation", json.dumps(record))
        self.assertEqual(write.returncode, 0, write.stderr)
        async def read():
            params = StdioServerParameters(command=sys.executable, args=self.launch + ["serve"])
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                result = await session.call_tool("get_context", {"query": "invoices", "domain": "trial"})
                self.assertFalse(result.isError)
                records = result.structuredContent["matches"]
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["sources"], ["external:source-01"])
        asyncio.run(read())

    def test_task_guidance_and_verbatim_input_through_fresh_clients(self):
        text = "  Friday note: café draft.\n\n- Revise this item.  \n"
        async def handoff():
            params = StdioServerParameters(command=sys.executable, args=self.launch + ["--write", "serve"])
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                hello = await session.initialize()
                self.assertIn("discover", hello.instructions)
                self.assertIn("capture_input", hello.instructions)
                # Lasting personal facts are saved even in conversations that aren't about Gizmo.
                self.assertIn("Even when the conversation is not about the workspace", hello.instructions)
                self.assertIn("never add details they did not say", hello.instructions)
                tools = {t.name: t for t in (await session.list_tools()).tools}
                discovery = tools["discover"]
                self.assertTrue({"task", "domain"} <= set(discovery.inputSchema["properties"]))
                self.assertIn("Example", discovery.description)
                capture = tools["capture_input"]
                self.assertTrue({"content", "coverage", "author", "captured", "tags"}
                                <= set(capture.inputSchema["properties"]))
                self.assertIn("verbatim", capture.description)
                self.assertEqual(capture.inputSchema["properties"]["tags"]["minItems"], 1)
                guide = await session.call_tool("discover", {
                    "task": "Capture an observation verbatim for later review", "domain": "inputs"})
                self.assertFalse(guide.isError)
                guidance = guide.structuredContent["guidance"]
                self.assertIn("capture_input", guidance["suggested_tools"])
                write = await session.call_tool("capture_input", {
                    "operation_id": "gw-input-1", "title": "Friday review",
                    "input_type": "observation", "content": text, "coverage": "full",
                    "author": "Pilot tester", "captured": "2026-11-29", "tags": ["pilot"],
                    "expected_revision": guide.structuredContent["revision"]})
                self.assertFalse(write.isError, write.content)
                source_id = write.structuredContent["result"]["source_id"]
            reader = StdioServerParameters(command=sys.executable, args=self.launch + ["serve"])
            async with stdio_client(reader) as streams, ClientSession(*streams) as session:
                await session.initialize()
                read = await session.call_tool("get_context", {"query": source_id, "domain": "inputs"})
                self.assertFalse(read.isError, read.content)
                matches = read.structuredContent["matches"]
                self.assertEqual([m["source_id"] for m in matches], [source_id])
                self.assertEqual(matches[0]["content"], text)
        asyncio.run(handoff())
