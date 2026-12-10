"""Capture completion and recovery, including an MCP response the client never reads."""
from contextlib import asynccontextmanager
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import LATEST_PROTOCOL_VERSION

from core import Core
import gateway
from store import Conflict


URL = "https://fixture.example.invalid/course"


def arguments(operation_id, revision, content=URL, coverage="reference", **extra):
    return dict(operation_id=operation_id, expected_revision=revision, title="Fictional course",
                input_type="external-article", content=content, coverage=coverage,
                author="Fixture author", captured="2026-01-01", tags=["fixture"], source_url=URL, **extra)


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / ".gizmo-workspace").touch()
        for args in [("init", "-q"), ("add", "."),
                     ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Seed")]:
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        self.core = Core(self.root, writable=True)
        self.seed = self.core.discover()["revision"]

    @asynccontextmanager
    async def client(self, *flags):
        params = StdioServerParameters(command=sys.executable,
            args=[gateway.__file__, "--workspace", str(self.root), *flags, "serve"])
        with (self.root / "stderr").open("w") as log:
            async with stdio_client(params, errlog=log) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    yield session

    async def test_lost_stdio_response_reconciles_under_original_identity(self):
        request = arguments("op-8bc", self.seed)
        messages = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": LATEST_PROTOCOL_VERSION,
                "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": "capture_input", "arguments": request}},
        ]
        # Send real SDK wire requests. This client deliberately discards all acknowledgments.
        with subprocess.Popen([sys.executable, gateway.__file__, "--workspace", str(self.root), "--write", "serve"],
                              stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              text=True) as process:
            try:
                for message in messages:
                    process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
                process.stdin.flush()
                deadline = time.monotonic() + 15
                while self.core.store.receipt(request["operation_id"]) is None and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                committed = self.core.store.receipt(request["operation_id"])
                self.assertIsNotNone(committed)
            finally:
                process.terminate()
        async with self.client() as session:
            recovered = await session.call_tool("get_capture_receipt",
                {"operation_id": request["operation_id"], "requested_capture": "retained_text"})
            self.assertFalse(recovered.isError)
            receipt = recovered.structuredContent["receipt"]
            self.assertEqual(receipt["revision"], committed["revision"])
            self.assertEqual(receipt["result"]["source_id"], committed["result"]["source_id"])
            self.assertFalse(receipt["result"]["satisfies_requested_capture"])
            self.assertTrue((await session.call_tool("capture_input", request)).isError)
        async with self.client("--write") as session:
            replay = (await session.call_tool("capture_input", request)).structuredContent
            self.assertEqual(replay["revision"], committed["revision"])
            self.assertEqual(replay["result"]["source_id"], committed["result"]["source_id"])
        self.assertEqual(len(self.core.find_input_captures(URL)["matches"]), 1)
        self.assertEqual(self.core.get_capture_receipt("op-missing")["status"], "not_found")
        with self.assertRaises(Conflict):
            self.core.capture_input(**{**request, "title": "A different request"})
        with self.assertRaises(Conflict):  # edits to existing records still need the current revision
            self.core.withdraw_input("op-new", committed["result"]["source_id"], "fixture", request["expected_revision"])

    def test_capture_date_keeps_the_source_precision_and_refuses_a_time_without_offset(self):
        content = lambda n: f"Opening. Main lesson {n}."
        args = lambda op, captured, n: {**arguments(op, self.seed, content(n), "full"), "captured": captured}
        # A time without an offset names no instant: refused, with a message asking for it.
        for n, captured in enumerate(("2026-01-01T11:58:00", "2026-01-01T11:58:00.5")):
            with self.subTest(captured=captured), self.assertRaisesRegex(ValueError, "timezone offset"):
                self.core.capture_input(**args("op-naive", captured, n))
        for n, captured in enumerate(("2026-01-01 11:58:00-08:00", "2026-01-01T11:58-08:00", "2026-13-01",
                                      "2026-02-30T10:00:00Z", "2026-01-01T25:00:00Z", "20260101", 20260101,
                                      "2026-01-01T11:58:00+0800")):
            with self.subTest(captured=captured), self.assertRaisesRegex(ValueError, "YYYY-MM-DD.*RFC 3339"):
                self.core.capture_input(**args("op-bad", captured, n))
        self.assertEqual(self.core.get_capture_receipt("op-naive")["status"], "not_found")
        self.assertEqual(self.core.get_capture_receipt("op-bad")["status"], "not_found")
        for n, captured in enumerate(("2026-01-01", "2026-01-01T17:20:42-08:00", "2026-01-02T01:20:42Z",
                                      "2026-01-01T17:20:42.250+05:30")):
            with self.subTest(captured=captured):
                saved = self.core.capture_input(**args(f"op-ok-{n}", captured, n))["result"]
                self.assertEqual(saved["captured"], captured)  # kept as sent
                self.assertTrue(saved["path"].startswith(f"inputs/{captured[:10]}-"), saved["path"])

    def test_reference_excerpt_summary_and_version_completeness(self):
        capture = self.core.capture_input
        with self.assertRaisesRegex(ValueError, "URL alone"):
            capture(**arguments("op-reject", self.seed, "[Fictional lesson](" + URL + ")", "full"))
        for links in (URL + "\n\n" + URL, f"{URL} {URL}", f"- {URL}\n1. [Lesson]({URL})"):
            with self.subTest(links=links), self.assertRaisesRegex(ValueError, "URL alone"):
                capture(**arguments("op-reject-multiple", self.seed, links, "full"))
        original = capture(**arguments("op-ref", self.seed, coverage="user_description"))
        first = original["result"]["source_id"]
        self.assertEqual(original["result"]["capture_kind"], "reference")
        excerpt = capture(**arguments("op-excerpt", original["revision"], "A partial lesson.", "excerpt",
                                      version_of_source_id=first))
        summary = capture(**arguments("op-summary", excerpt["revision"], "An interpretation.", "summary"))
        retained = capture(**arguments("op-text", summary["revision"], "Opening. Main lesson. Conclusion.", "full",
                                       version_of_source_id=first))
        matches = self.core.find_input_captures(URL, "retained_text")["matches"]
        self.assertEqual({row["capture_kind"] for row in matches}, {"reference", "excerpt", "summary", "retained_text"})
        self.assertEqual([row["source_id"] for row in matches if row["satisfies_requested_capture"]],
                         [retained["result"]["source_id"]])
        self.assertTrue(all(row["author"] == "Fixture author" for row in matches))
        self.assertFalse(any(row["satisfies_requested_capture"]
                             for row in self.core.find_input_captures(URL, "original_media")["matches"]))
        self.assertEqual(self.core.get_context(first, "inputs")["matches"][0]["content"], URL)
        self.assertEqual(retained["result"]["version_of_source_id"], first)
        with self.assertRaisesRegex(ValueError, "same input"):
            capture(**arguments("op-duplicate", retained["revision"], "Opening. Main lesson. Conclusion.", "full",
                               version_of_source_id=retained["result"]["source_id"]))
        withdrawn = self.core.withdraw_input("op-withdraw", first, "Synthetic test", retained["revision"])
        status = self.core.get_capture_receipt("op-ref")
        self.assertEqual(status["receipt"]["revision"], withdrawn["revision"])
        self.assertEqual(status["status"], "withdrawn")
        self.assertNotIn("source-url", status["receipt"]["result"])
