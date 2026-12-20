"""Core records when and by which app each input and record was saved (fictional workspaces only)."""
import asyncio
from datetime import datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import gizmo_core

from core import Core
import provenance
import fixtures

HERE = Path(gizmo_core.RUNTIME)


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Provenance")
        self.core = Core(self.root, writable=True)

    def rev(self):
        return self.core.discover()["revision"]

    def capture(self, op="op-prov-1", **extra):
        args = dict(operation_id=op, title="Fictional jog note", input_type="observation",
                    content="I jog 2 mi to the fictional gym at 6am.", coverage="full", author="Test user",
                    captured="2026-12-06", tags=["fitness"], expected_revision=self.rev())
        args.update(extra)
        return self.core.capture_input(**args)

    def test_input_records_local_time_app_and_conversation(self):
        token = provenance.CLIENT.set("fictional-app 1.2")
        try:
            saved = self.capture(conversation="claude://fictional/session-42")["result"]
        finally:
            provenance.CLIENT.reset(token)
        stamped = datetime.fromisoformat(saved["saved_at"])
        self.assertIsNotNone(stamped.utcoffset(), "saved_at carries its UTC offset")
        self.assertEqual(saved["saved_by"], "fictional-app 1.2")
        found = self.core.get_context(saved["source_id"], domain="inputs")["matches"][0]
        self.assertEqual(found["saved_by"], "fictional-app 1.2")
        self.assertEqual(found["conversation"], "claude://fictional/session-42")
        self.assertEqual(found["saved_at"], saved["saved_at"])

    def test_retry_keeps_the_first_save_time(self):
        first = self.capture()
        again = self.core.capture_input(operation_id="op-prov-1", title="Fictional jog note", input_type="observation",
                                        content="I jog 2 mi to the fictional gym at 6am.", coverage="full",
                                        author="Test user", captured="2026-12-06", tags=["fitness"],
                                        expected_revision=first["revision"])
        self.assertEqual(again["result"]["saved_at"], first["result"]["saved_at"])

    def test_unknown_app_is_omitted_not_invented(self):
        saved = self.capture()["result"]
        self.assertIn("saved_at", saved)
        self.assertNotIn("saved_by", saved)

    def test_conversation_must_be_one_short_reference(self):
        with self.assertRaisesRegex(ValueError, "one short link or ID"):
            self.capture(conversation="line one\nline two")

    def test_reference_takes_its_source_url_from_a_url_only_body(self):
        link = "https://fixture.example.invalid/fictional-jog-route"
        saved = self.capture(op="op-prov-ref", content=link, coverage="reference")["result"]
        self.assertEqual(saved["source-url"], link)
        self.assertEqual(saved["capture_kind"], "reference")
        self.assertEqual(len(self.core.find_input_captures(link)["matches"]), 1)
        with self.assertRaisesRegex(ValueError, "differs from source_url"):
            self.capture(op="op-prov-ref-2", content=link, coverage="reference",
                         source_url="https://fixture.example.invalid/other")
        with self.assertRaisesRegex(ValueError, "user_description"):
            self.capture(op="op-prov-ref-3", content=f"Fictional route to the gym: {link}", coverage="reference")

    def test_several_links_are_not_sent_back_and_forth_between_coverages(self):
        links = "- https://fixture.example.invalid/route-a\n- https://fixture.example.invalid/route-b"
        # Each refusal names the coverage that accepts a list of links, instead of pointing at the other refusal.
        for coverage in ("full", "reference"):
            with self.subTest(coverage=coverage), self.assertRaisesRegex(ValueError, "several links.*user_description"):
                self.capture(op=f"op-prov-links-{coverage}", content=links, coverage=coverage)
        saved = self.capture(op="op-prov-links", content=links, coverage="user_description")["result"]
        self.assertEqual(saved["capture_kind"], "reference")

    def test_observations_and_corrections_are_stamped(self):
        source = self.capture()["result"]["source_id"]
        token = provenance.CLIENT.set("fictional-app 1.2")
        try:
            note = self.core.capture_observation("op-prov-obs", "fitness", "Jog", "Jogs 2 mi to the gym.",
                                                 [source], self.rev())
        finally:
            provenance.CLIENT.reset(token)
        self.assertEqual(note["result"]["saved_by"], "fictional-app 1.2")
        fixed = self.core.correct_record("op-prov-fix", "op-prov-obs", "Wording", self.rev(), text="Jogs 2 mi to the gym at 6am.")
        self.assertIn("saved_at", fixed["result"])
        self.assertNotIn("saved_by", fixed["result"], "a correction by an unidentified app does not inherit the original app")

    def test_relay_app_and_session_are_recorded_and_unsafe_values_dropped(self):
        self.assertEqual(provenance.connection("claude-code", "2.1", {"gizmo/app": "claude-code", "gizmo/session": "abc-123"}),
                         {"saved_by": "claude-code 2.1", "app": "claude-code", "session": "abc-123"})
        self.assertEqual(provenance.connection("x", None, {"gizmo/app": "bad\nlabel", "gizmo/session": "a" * 500}),
                         {"saved_by": "x"})
        self.assertIsNone(provenance.connection(None, None, None))
        token = provenance.CLIENT.set({"saved_by": "claude-code 2.1", "app": "claude-code", "session": "abc-123"})
        try:
            saved = self.capture()["result"]
        finally:
            provenance.CLIENT.reset(token)
        self.assertEqual((saved["app"], saved["session"]), ("claude-code", "abc-123"))

    def test_shared_server_records_app_and_session_from_the_relay(self):
        import os, signal, subprocess, time
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        sock = self.root.parent / "run" / "c.sock"
        log = open(self.root.parent / "server.log", "ab")
        server = subprocess.Popen([sys.executable, str(HERE / "gateway.py"), "--workspace", str(self.root), "--write",
                                   "serve-socket", "--socket", str(sock)], stdout=subprocess.DEVNULL, stderr=log)
        self.addCleanup(lambda: server.poll() is None and server.kill())
        deadline = time.monotonic() + 20
        while not sock.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        params = StdioServerParameters(command=sys.executable, args=[str(HERE / "gizmo_relay.py"), "--socket", str(sock),
                                       "--app", "claude-code"], env={"PATH": os.environ.get("PATH", ""),
                                                                     "CLAUDE_CODE_SESSION_ID": "session-xyz"})

        async def scenario():
            async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                rev = (await session.call_tool("discover", {})).structuredContent["revision"]
                result = await session.call_tool("capture_input", {
                    "operation_id": "op-prov-relay", "title": "Fictional", "input_type": "observation",
                    "content": "A fictional fact.", "coverage": "full", "author": "Test user",
                    "captured": "2026-12-06", "tags": ["fiction"], "expected_revision": rev})
                return result.structuredContent["result"]

        saved = asyncio.run(scenario())
        server.send_signal(signal.SIGTERM); server.wait(20); log.close()
        self.assertEqual((saved["app"], saved["session"]), ("claude-code", "session-xyz"))
        self.assertIn("saved_by", saved)

    def test_saves_and_call_timings_record_the_core_build_and_app(self):
        from core_version import BUILD
        saved = self.capture(op="op-prov-build")["result"]
        self.assertEqual(saved["core"], BUILD["label"])
        import calllog, json as _json
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.types import Implementation
        params = StdioServerParameters(command=sys.executable,
                                       args=[str(HERE / "gateway.py"), "--workspace", str(self.root), "--write", "serve"])

        async def scenario():
            async with stdio_client(params) as (r, w), ClientSession(
                    r, w, client_info=Implementation(name="fictional-app", version="2.0")) as session:
                await session.initialize()
                await session.call_tool("discover", {})
        asyncio.run(scenario())
        folder = calllog.folder_for(self.root)
        rows = [_json.loads(l) for l in (folder / "metrics.jsonl").read_text().splitlines()] if folder else []
        discover = [r for r in rows if r.get("tool") == "discover"]
        self.assertTrue(discover, "the call was measured")
        self.assertEqual(discover[-1]["saved_by"], "fictional-app 2.0")
        self.assertEqual(discover[-1]["core_build"], BUILD["label"])

    def test_gateway_records_the_connected_app(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.types import Implementation

        params = StdioServerParameters(command=sys.executable,
                                       args=[str(HERE / "gateway.py"), "--workspace", str(self.root), "--write", "serve"])

        async def scenario():
            async with stdio_client(params) as (r, w), ClientSession(
                    r, w, client_info=Implementation(name="fictional-desktop", version="9.9")) as session:
                await session.initialize()
                rev = (await session.call_tool("discover", {})).structuredContent["revision"]
                result = await session.call_tool("capture_input", {
                    "operation_id": "op-prov-mcp", "title": "Fictional", "input_type": "observation",
                    "content": "A fictional fact.", "coverage": "full", "author": "Test user",
                    "captured": "2026-12-06", "tags": ["fiction"], "expected_revision": rev})
                self.assertFalse(result.isError, result.content)
                return result.structuredContent["result"]

        saved = asyncio.run(scenario())
        self.assertEqual(saved["saved_by"], "fictional-desktop 9.9")


if __name__ == "__main__":
    unittest.main()
