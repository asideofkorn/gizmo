"""Shared local server and relay (DR-026), with fictional workspaces and fake servers only."""
import asyncio
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest

import gizmo_core

import gizmo_relay
import fixtures

HERE = Path(gizmo_core.RUNTIME)
RELAY = HERE / "gizmo_relay.py"


def request(ident, method, params=None):
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}


INIT = request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "fictional-app", "version": "1"}})
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


class FakeServer:
    """One listening socket that serves exactly one connection with a handler, in a thread."""

    def __init__(self, path, handler):
        self.path, self.handler, self.seen, self.error = path, handler, [], None
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(1)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            conn, _ = self.listener.accept()
            with conn, conn.makefile("rb") as reader:
                def read():
                    line = reader.readline()
                    message = json.loads(line)
                    self.seen.append(message)
                    return message

                def reply(ident, result):
                    conn.sendall(json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}).encode() + b"\n")

                self.handler(read, reply)
        except Exception as exc:  # surfaced by the test via .error
            self.error = exc
        finally:
            self.listener.close()
            Path(self.path).unlink(missing_ok=True)

    def join(self):
        self.thread.join(10)
        if self.error:
            raise self.error


def handshake(read, reply):
    init = read()
    reply(init["id"], {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "fake", "version": "1"}})
    assert read()["method"] == "notifications/initialized"
    return init


class RelayTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sock = Path(temp.name) / "s"

    def start_relay(self, wait=5, *extra, env=None):
        clean = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_SESSION_ID"}
        proc = subprocess.Popen([sys.executable, str(RELAY), "--socket", str(self.sock), "--wait", str(wait), *extra],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={**clean, **(env or {})})
        self.addCleanup(proc.kill)
        return proc

    def write(self, proc, message):
        proc.stdin.write(json.dumps(message).encode() + b"\n")
        proc.stdin.flush()

    def read(self, proc):
        return json.loads(proc.stdout.readline())

    def test_restart_replays_initialize_and_hides_it_from_the_app(self):
        def first(read, reply):
            handshake(read, reply)
            call = read()
            reply(call["id"], {"server": "a"})

        def second(read, reply):
            init = handshake(read, reply)
            assert str(init["id"]).startswith(gizmo_relay.REINIT_PREFIX), init
            assert init["params"] == INIT["params"], "replays the app's own initialize"
            call = read()
            reply(call["id"], {"server": "b"})

        a = FakeServer(self.sock, first)
        proc = self.start_relay()
        self.write(proc, INIT)
        self.assertEqual(self.read(proc)["id"], 1)
        self.write(proc, INITIALIZED)
        self.write(proc, request(2, "tools/call"))
        self.assertEqual(self.read(proc), {"jsonrpc": "2.0", "id": 2, "result": {"server": "a"}})
        a.join()  # the first server is gone, as after a deploy
        b = FakeServer(self.sock, second)
        self.write(proc, request(3, "tools/call"))
        self.assertEqual(self.read(proc), {"jsonrpc": "2.0", "id": 3, "result": {"server": "b"}})
        b.join()
        self.assertEqual([m.get("method") for m in b.seen], ["initialize", "notifications/initialized", "tools/call"])

    def test_app_label_and_session_ride_on_initialize_and_its_replay(self):
        def first(read, reply):
            init = handshake(read, reply)
            assert init["params"]["_meta"] == {"gizmo/app": "claude-code", "gizmo/session": "session-123"}, init

        def second(read, reply):
            init = handshake(read, reply)
            assert init["params"]["_meta"]["gizmo/session"] == "session-123", init

        a = FakeServer(self.sock, first)
        proc = self.start_relay(5, "--app", "claude-code", env={"CLAUDE_CODE_SESSION_ID": "session-123"})
        self.write(proc, INIT)
        self.read(proc)
        self.write(proc, INITIALIZED)
        a.join()
        b = FakeServer(self.sock, second)
        b.join()

    def test_call_in_flight_during_restart_gets_a_retryable_error(self):
        def drops(read, reply):
            handshake(read, reply)
            read()  # receives the call, then dies without answering

        a = FakeServer(self.sock, drops)
        proc = self.start_relay()
        self.write(proc, INIT)
        self.read(proc)
        self.write(proc, INITIALIZED)
        self.write(proc, request(7, "tools/call"))
        answer = self.read(proc)
        a.join()
        self.assertEqual(answer["id"], 7)
        self.assertIn("Retry", answer["error"]["message"])
        self.assertIn("operation_id", answer["error"]["message"])

    def test_waits_for_a_server_that_starts_late(self):
        proc = self.start_relay(wait=10)
        time.sleep(0.3)
        late = FakeServer(self.sock, handshake)
        self.write(proc, INIT)
        self.assertEqual(self.read(proc)["id"], 1)
        self.write(proc, INITIALIZED)
        late.join()

    def test_exits_when_no_server_appears(self):
        proc = self.start_relay(wait=0.2)
        self.assertEqual(proc.wait(10), 1)


def closed(read):
    """Wait until the relay closes this connection (it restarted itself)."""
    try:
        read()
    except ValueError:
        return True
    return False


class RelayFileCase(unittest.TestCase):
    """Helpers for a relay run from a temporary copy of its file, which a test then replaces."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.sock = self.dir / "s"
        self.script = self.dir / "relay.py"
        self.script.write_bytes(RELAY.read_bytes())
        self.marker = self.dir / "marker"

    def start(self, **env):
        clean = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", gizmo_relay.RESUME_ENV)}
        proc = subprocess.Popen([sys.executable, "-I", str(self.script), "--socket", str(self.sock), "--wait", "5"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={**clean, "GIZMO_RELAY_CHECK_SECONDS": "0.05", "GIZMO_RELAY_SETTLE_SECONDS": "0.1",
                                     "RELAY_TEST_MARKER": str(self.marker), **env})
        self.addCleanup(proc.kill)
        return proc

    def replace(self, text):
        """Install a new relay file the way a deploy does: write beside it, then rename over it."""
        staged = self.dir / "relay.py.new"
        staged.write_text(text)
        os.replace(staged, self.script)

    def updated(self):
        # The new version proves it runs by writing its process ID to the marker file at start-up.
        source = RELAY.read_text()
        anchor = 'CHECK_SECONDS = 1.0\n'
        return source.replace(anchor, anchor + 'if os.environ.get("RELAY_TEST_MARKER"):\n'
                              '    Path(os.environ["RELAY_TEST_MARKER"]).write_text(str(os.getpid()))\n', 1)

    def write(self, proc, message):
        proc.stdin.write(json.dumps(message).encode() + b"\n")
        proc.stdin.flush()

    def read(self, proc):
        return json.loads(proc.stdout.readline())

    def begin(self, proc):
        self.write(proc, INIT)
        self.assertEqual(self.read(proc)["id"], 1)
        self.write(proc, INITIALIZED)

    def wait_for(self, check, seconds=10):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check():
                return True
            time.sleep(0.02)
        return False



class SelfUpdateTests(RelayFileCase):
    """A deploy replaces the relay file; running relays restart into it at a quiet moment, app unaware."""

    def test_a_replaced_file_restarts_the_relay_in_place(self):
        def old(read, reply):
            handshake(read, reply)
            call = read()
            reply(call["id"], {"server": "old"})
            assert closed(read), "the relay closes its connection when it restarts"

        def new(read, reply):
            init = handshake(read, reply)
            assert str(init["id"]).startswith(gizmo_relay.REINIT_PREFIX), init
            assert init["params"] == INIT["params"], "the app's own initialize is replayed"
            call = read()
            reply(call["id"], {"server": "new"})

        a = FakeServer(self.sock, old)
        proc = self.start()
        self.begin(proc)
        self.write(proc, request(2, "tools/call"))
        self.assertEqual(self.read(proc)["result"], {"server": "old"})
        self.replace(self.updated())
        a.join()
        self.assertTrue(self.wait_for(self.marker.exists))
        self.assertEqual(self.marker.read_text(), str(proc.pid), "same process: exec, not a new relay")
        b = FakeServer(self.sock, new)
        self.write(proc, request(3, "tools/call"))
        self.assertEqual(self.read(proc), {"jsonrpc": "2.0", "id": 3, "result": {"server": "new"}})
        b.join()
        self.assertIsNone(proc.poll())

    def test_a_call_in_flight_finishes_before_the_restart(self):
        received, release = threading.Event(), threading.Event()

        def slow(read, reply):
            handshake(read, reply)
            call = read()
            received.set()
            release.wait(10)
            reply(call["id"], {"server": "old"})
            assert closed(read)

        a = FakeServer(self.sock, slow)
        proc = self.start()
        self.begin(proc)
        self.write(proc, request(4, "tools/call"))
        self.assertTrue(received.wait(10))
        self.replace(self.updated())
        time.sleep(0.5)  # many check intervals: the relay must wait for the answer
        self.assertFalse(self.marker.exists())
        release.set()
        self.assertEqual(self.read(proc), {"jsonrpc": "2.0", "id": 4, "result": {"server": "old"}})
        a.join()
        self.assertTrue(self.wait_for(self.marker.exists))

    def test_a_broken_file_is_skipped_until_fixed(self):
        def old(read, reply):
            handshake(read, reply)
            call = read()
            reply(call["id"], {"server": "old"})
            assert closed(read)

        def new(read, reply):
            handshake(read, reply)
            call = read()
            reply(call["id"], {"server": "new"})

        a = FakeServer(self.sock, old)
        proc = self.start()
        self.begin(proc)
        self.replace("this is not python (\n")
        time.sleep(0.4)  # many check intervals; the relay keeps running the code it has
        self.write(proc, request(5, "tools/call"))
        self.assertEqual(self.read(proc)["result"], {"server": "old"})
        self.assertFalse(self.marker.exists())
        self.replace(self.updated())
        a.join()
        self.assertTrue(self.wait_for(self.marker.exists))
        b = FakeServer(self.sock, new)
        self.write(proc, request(6, "tools/call"))
        self.assertEqual(self.read(proc)["result"], {"server": "new"})
        b.join()

    def test_a_truncated_file_that_compiles_is_not_run(self):
        def old(read, reply):
            handshake(read, reply)
            call = read()
            reply(call["id"], {"server": "old"})

        a = FakeServer(self.sock, old)
        proc = self.start()
        self.begin(proc)
        source = self.updated()
        cut = source[:source.index("class Relay:")]  # valid Python, but without the relay
        self.replace(cut)
        time.sleep(0.5)
        self.write(proc, request(8, "tools/call"))
        self.assertEqual(self.read(proc)["result"], {"server": "old"})
        self.assertFalse(self.marker.exists())
        a.join()

    def test_self_update_can_be_turned_off(self):
        def old(read, reply):
            handshake(read, reply)
            call = read()
            reply(call["id"], {"server": "old"})

        a = FakeServer(self.sock, old)
        proc = self.start(GIZMO_RELAY_SELF_UPDATE="0")
        self.begin(proc)
        self.replace(self.updated())
        time.sleep(0.4)
        self.write(proc, request(7, "tools/call"))
        self.assertEqual(self.read(proc)["result"], {"server": "old"})
        self.assertFalse(self.marker.exists())
        a.join()


TOOLS = [{"name": "alpha", "description": "Fictional", "inputSchema": {"type": "object", "properties": {}}},
         {"name": "beta", "description": "Fictional", "inputSchema": {"type": "object", "properties": {}}}]
CHANGED = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}


class ToolRefreshTests(RelayFileCase):
    """After a reconnection the app is told once if the server's tools differ from the list it has."""

    def lists(self, tools, *, probed, then_closed=False):
        """A server that offers these tools; probed: the relay asks for them itself before anything else."""
        def handler(read, reply):
            handshake(read, reply)
            if probed:
                ask = read()
                assert ask["method"] == "tools/list", ask
                assert ask["id"].startswith(gizmo_relay.TOOLS_PREFIX), ask
                reply(ask["id"], {"tools": tools})
            while True:
                call = read()
                if call["method"] == "tools/list":
                    reply(call["id"], {"tools": tools})
                    if not probed and not then_closed:
                        return  # this server goes away, as in a deploy
                else:
                    reply(call["id"], {"server": "answered"})
                    if not then_closed:
                        return
                if then_closed:
                    assert closed(read)
                    return
        return FakeServer(self.sock, handler)

    def begin_listed(self, tools=TOOLS, **options):
        first = self.lists(tools, probed=False, **options)
        proc = self.start()
        self.begin(proc)
        self.write(proc, request("list-1", "tools/list"))
        self.assertEqual(self.read(proc)["result"], {"tools": tools})
        return first, proc

    def test_no_notification_when_the_tools_are_the_same(self):
        first, proc = self.begin_listed()
        first.join()
        # The same tools in another order are the same list.
        second = self.lists(TOOLS[::-1], probed=True)
        self.write(proc, request(2, "tools/call"))
        self.assertEqual(self.read(proc), {"jsonrpc": "2.0", "id": 2, "result": {"server": "answered"}})
        second.join()

    def test_one_notification_after_a_restart_with_other_tools(self):
        changed = [TOOLS[0], {**TOOLS[1], "inputSchema": {"type": "object", "properties": {"approval": {}}}}]
        first, proc = self.begin_listed()
        first.join()
        second = self.lists(changed, probed=True)
        self.assertEqual(self.read(proc), CHANGED)
        self.write(proc, request(2, "tools/call"))
        self.assertEqual(self.read(proc)["id"], 2)
        second.join()
        # Another restart with the list the app was already told about says nothing more.
        third = self.lists(changed, probed=True)
        self.write(proc, request(3, "tools/call"))
        self.assertEqual(self.read(proc)["id"], 3)
        third.join()

    def test_an_app_that_never_listed_tools_is_told_nothing(self):
        first = FakeServer(self.sock, handshake)
        proc = self.start()
        self.begin(proc)
        first.join()

        def second(read, reply):
            handshake(read, reply)
            call = read()
            assert call["method"] == "tools/call", call
            reply(call["id"], {"server": "answered"})

        b = FakeServer(self.sock, second)
        self.write(proc, request(2, "tools/call"))
        self.assertEqual(self.read(proc)["id"], 2)
        b.join()

    def restart_in_place(self, first, proc):
        self.replace(self.updated())
        first.join()
        self.assertTrue(self.wait_for(self.marker.exists))
        self.assertEqual(self.marker.read_text(), str(proc.pid))

    def test_a_relay_restarted_in_place_stays_quiet_when_the_tools_are_the_same(self):
        first, proc = self.begin_listed(then_closed=True)
        self.restart_in_place(first, proc)
        second = self.lists(TOOLS, probed=True)
        self.write(proc, request(2, "tools/call"))
        self.assertEqual(self.read(proc)["id"], 2)
        second.join()

    def test_a_relay_restarted_in_place_tells_the_app_once_about_other_tools(self):
        first, proc = self.begin_listed(then_closed=True)
        self.restart_in_place(first, proc)
        second = self.lists(TOOLS[:1], probed=True)
        self.assertEqual(self.read(proc), CHANGED)
        self.write(proc, request(2, "tools/call"))
        self.assertEqual(self.read(proc)["id"], 2)
        second.join()

    def test_a_session_handed_over_by_an_older_relay_is_told_once(self):
        older = RELAY.read_text().replace(', "tools": self.tools}', "}", 1)
        self.assertNotEqual(older, RELAY.read_text())
        self.script.write_text(older)
        first, proc = self.begin_listed(then_closed=True)
        self.restart_in_place(first, proc)
        second = self.lists(TOOLS, probed=True)
        self.assertEqual(self.read(proc), CHANGED)
        self.write(proc, request(2, "tools/call"))
        self.assertEqual(self.read(proc)["id"], 2)
        second.join()
        third = self.lists(TOOLS, probed=True)
        self.write(proc, request(3, "tools/call"))
        self.assertEqual(self.read(proc)["id"], 3)
        third.join()

    def test_a_list_request_cut_off_by_a_restart_does_not_block_self_update(self):
        def drops(read, reply):
            handshake(read, reply)
            read()

        def after(read, reply):
            handshake(read, reply)
            assert closed(read)

        first = FakeServer(self.sock, drops)
        proc = self.start()
        self.begin(proc)
        self.write(proc, request("list-1", "tools/list"))
        self.assertIn("Retry", self.read(proc)["error"]["message"])
        first.join()
        second = FakeServer(self.sock, after)
        self.restart_in_place(second, proc)


class RealServerToolRefreshTests(RelayFileCase):
    """The real shared server, restarted under a live MCP client session."""

    def serve(self, root, *flags):
        with open(self.dir / "server.log", "ab") as log:
            server = subprocess.Popen([sys.executable, str(HERE / "gateway.py"), "--workspace", str(root), *flags,
                                       "serve-socket", "--socket", str(self.sock)],
                                      stdout=subprocess.DEVNULL, stderr=log)
        self.addCleanup(lambda: server.poll() is None and server.kill())
        self.assertTrue(self.wait_for(self.sock.exists, 20))
        return server

    def stop(self, server):
        server.send_signal(signal.SIGTERM)
        server.wait(20)

    def test_only_a_server_with_other_tools_prompts_a_new_list(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        root = fixtures.synthetic_workspace(self.dir / "ws", "Tool refresh")
        params = StdioServerParameters(command=sys.executable, args=["-I", str(self.script), "--socket", str(self.sock)],
                                       env={"PATH": os.environ.get("PATH", ""), "TMPDIR": str(self.dir)})
        told = []

        async def notified(message):
            if getattr(getattr(message, "root", None), "method", None) == CHANGED["method"]:
                told.append(message)

        async def names(session):
            return {tool.name for tool in (await session.list_tools()).tools}

        async def scenario(server):
            async with stdio_client(params) as (r, w), ClientSession(r, w, message_handler=notified) as session:
                started = await session.initialize()
                self.assertTrue(started.capabilities.tools.listChanged)
                self.assertNotIn("capture_input", await names(session))
                self.stop(server)
                server = self.serve(root)
                await session.call_tool("discover", {})
                self.assertEqual(told, [], "the same build lists the same tools")
                self.stop(server)
                server = self.serve(root, "--write")
                for _ in range(200):
                    if told:
                        break
                    await asyncio.sleep(0.05)
                self.assertEqual(len(told), 1)
                self.assertIn("capture_input", await names(session))
                self.stop(server)

        asyncio.run(scenario(self.serve(root)))


class RealServerSelfUpdateTests(RelayFileCase):
    """An MCP client session keeps working across a relay update, against the real shared server."""

    def test_a_session_keeps_working_across_a_relay_update(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        root = fixtures.synthetic_workspace(self.dir / "ws", "Relay update")
        log = open(self.dir / "server.log", "ab")
        self.addCleanup(log.close)
        server = subprocess.Popen([sys.executable, str(HERE / "gateway.py"), "--workspace", str(root), "--write",
                                   "--apply", "serve-socket", "--socket", str(self.sock)],
                                  stdout=subprocess.DEVNULL, stderr=log)
        self.addCleanup(lambda: server.poll() is None and server.kill())
        self.assertTrue(self.wait_for(self.sock.exists, 20))
        params = StdioServerParameters(command=sys.executable, args=["-I", str(self.script), "--socket", str(self.sock)],
                                       env={"PATH": os.environ.get("PATH", ""), "TMPDIR": str(self.dir),
                                            "GIZMO_RELAY_CHECK_SECONDS": "0.05", "GIZMO_RELAY_SETTLE_SECONDS": "0.1",
                                            "RELAY_TEST_MARKER": str(self.marker)})
        notes = self.dir / "notes.md"
        notes.write_text("Fictional notes.\n")

        async def scenario():
            async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                before = (await session.call_tool("discover", {})).structuredContent["revision"]
                self.replace(self.updated())
                for _ in range(200):
                    if self.marker.exists():
                        break
                    await asyncio.sleep(0.05)
                saved = await session.call_tool("capture_file", {
                    "operation_id": "op-after-update", "expected_revision": before, "path": str(notes),
                    "filename": "Clear name.md"})
                return saved

        saved = asyncio.run(scenario())
        self.assertTrue(self.marker.exists(), "the relay restarted into the new file")
        self.assertFalse(saved.isError, saved.content)
        row = saved.structuredContent["result"]
        self.assertEqual((row["filename"], row["original_filename"]), ("Clear name.md", "notes.md"))
        server.send_signal(signal.SIGTERM)
        server.wait(20)


class ApplyProfileTests(unittest.TestCase):
    """--apply: any agent may apply confirmed proposals; review stays with the operator (--execute)."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Apply profile")

    def tools(self, **flags):
        import gateway
        server = gateway.build_server(self.root, True, **flags)
        return {tool.name for tool in asyncio.run(server.list_tools())}

    def test_apply_executes_confirmed_proposals_without_review_tools(self):
        review = {"review_domain_change", "request_claim_repair", "bootstrap_domain",
                  "rollback_domain", "requeue_evolution_work", "close_evolution_batch"}
        apply_tools = self.tools(can_execute=True, can_review=False)
        self.assertIn("execute_operation", apply_tools)
        self.assertLessEqual({"update_claim", "correct_claim"}, apply_tools)
        self.assertFalse(review & apply_tools)
        self.assertTrue(review <= self.tools(can_execute=True))  # --execute keeps operator review
        self.assertNotIn("execute_operation", self.tools(can_execute=False))

    def test_apply_profile_adds_a_recipe_and_cannot_review(self):
        from core import Core
        from test_capture_routing import INGREDIENT, RECIPE_TEXT, revision
        core = Core(self.root, writable=True, can_execute=True, can_review=False)
        rev = core.discover()["revision"]
        saved = core.capture_input(operation_id="op-apply-cap", title="Lentil soup card", input_type="recipe",
                                   content=RECIPE_TEXT, coverage="full", author="Recipe card", captured="2026-11-29",
                                   tags=["recipe"], expected_revision=rev)
        yes = fixtures.approval(core)
        proposal = core.propose_operation("op-apply-prop", "create_recipe", {
            "recipe_id": "lentil-soup", "input_id": saved["result"]["source_id"], "revision": revision(),
            "ingredients": [INGREDIENT], "confirmed_at": "2026-11-30T12:05:00Z",
            "provenance": ["User confirmed the transcription"]}, core.discover()["revision"])
        core.execute_operation("op-apply-exec", "op-apply-prop", proposal["revision"], True, **yes)
        names = [m["id"] for m in core.get_context("lentil soup", domain="recipes")["matches"]]
        self.assertIn("lentil-soup", names)
        self.assertFalse(core._evolution().can_execute)
        with self.assertRaises(ValueError):
            Core(self.root, writable=True, can_execute=False, can_review=True)

    def test_apply_requires_write(self):
        proc = subprocess.run([sys.executable, str(HERE / "gateway.py"), "--workspace", str(self.root), "--apply",
                               "call", "discover"], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--apply requires --write", proc.stderr)


class SharedServerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Shared server")
        self.sock = Path(temp.name) / "run" / "core.sock"
        # A file, never an undrained pipe: the server and its children all write diagnostics to stderr,
        # and a full pipe would block them (as launchd's log file never does).
        self.log = Path(temp.name) / "server.log"

    def start_server(self, *extra):
        with open(self.log, "ab") as log:
            proc = subprocess.Popen([sys.executable, str(HERE / "gateway.py"), "--workspace", str(self.root), *extra,
                                     "serve-socket", "--socket", str(self.sock)],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.monotonic() + 20
        while not self.sock.exists():
            if proc.poll() is not None:
                self.fail(self.log.read_text())
            if time.monotonic() > deadline:
                self.fail("server did not start")
            time.sleep(0.05)
        return proc

    def stop_server(self, proc):
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(20), 0)

    def test_socket_is_owner_only(self):
        self.stop_server(self.start_server("--write"))
        server = self.start_server("--write")
        self.assertEqual(stat.S_IMODE(self.sock.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.sock.stat().st_mode), 0o600)
        self.stop_server(server)
        self.assertFalse(self.sock.exists())

    def test_refuses_a_folder_others_can_open(self):
        self.sock.parent.mkdir(mode=0o755)
        os.chmod(self.sock.parent, 0o755)
        proc = subprocess.run([sys.executable, str(HERE / "gateway.py"), "--workspace", str(self.root), "--write",
                               "serve-socket", "--socket", str(self.sock)], capture_output=True, text=True, timeout=60)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("0700", proc.stderr)

    def test_worker_profiles_are_refused(self):
        proc = subprocess.run([sys.executable, str(HERE / "gateway.py"), "--workspace", str(self.root),
                               "--evolution-worker-id", "w1", "serve-socket", "--socket", str(self.sock)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("workers keep their own", proc.stderr)

    def test_apps_share_writes_keep_authority_and_survive_a_restart(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(command=sys.executable, args=[str(RELAY), "--socket", str(self.sock)])
        server = self.start_server("--write", "--apply")

        async def call(session, tool, arguments):
            result = await session.call_tool(tool, arguments)
            self.assertFalse(result.isError, result.content)
            data = result.structuredContent
            return data.get("result", data)

        async def scenario():
            nonlocal server
            async with stdio_client(params) as (ar, aw), stdio_client(params) as (br, bw):
                async with ClientSession(ar, aw) as a, ClientSession(br, bw) as b:
                    await a.initialize()
                    await b.initialize()
                    names = {tool.name for tool in (await a.list_tools()).tools}
                    self.assertIn("capture_input", names)
                    self.assertIn("execute_operation", names)  # apps may apply confirmed changes
                    self.assertNotIn("review_domain_change", names)  # review stays with the operator
                    revision = (await call(a, "discover", {}))["revision"]
                    saved = await call(a, "capture_input", {
                        "operation_id": "op-shared-1", "title": "Fictional note", "input_type": "observation",
                        "content": "The fictional heron visits the pond on Tuesdays.", "coverage": "full",
                        "author": "Test", "captured": "2026-12-06", "tags": ["fiction"],
                        "expected_revision": revision})
                    source = saved["result"]["source_id"] if "result" in saved else saved["source_id"]
                    seen = await call(b, "get_context", {"query": "fictional heron pond"})
                    self.assertIn(source, json.dumps(seen))
                    # Deploy: stop the server and start a new one; the sessions stay open.
                    self.stop_server(server)
                    server = self.start_server("--write", "--apply")
                    after = await call(a, "discover", {})
                    self.assertNotEqual(after["revision"], revision)
                    again = await call(b, "get_context", {"query": "fictional heron pond"})
                    self.assertIn(source, json.dumps(again))

        asyncio.run(scenario())
        self.stop_server(server)


if __name__ == "__main__":
    unittest.main()
