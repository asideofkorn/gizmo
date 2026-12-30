"""serve-http runs tools in worker threads: what overlaps, what waits its turn, and what requests never share.

Nothing here times anything. Tools are held on events, so an overlap either happens or the test's deadline ends it.
"""

import asyncio
import functools
import json
import threading
import unittest
from unittest.mock import patch

import httpx

import gizmo_core
from test_remote_gateway import CLIENT, INTROSPECT, ISSUER, RESOURCE, SECRET, GatewayCase, claims, remote, served

core = gizmo_core.load("core")
evolution = gizmo_core.load("evolution")
provenance = gizmo_core.load("provenance")
read_session = gizmo_core.load("read_session")
request_metrics = gizmo_core.load("request_metrics")

DEADLINE = 30  # seconds before a held call counts as a deadlock
OTHER = "fixture-other-connector"
TOKENS = {f"{app}-{kind}": claims(scope, client_id=client)
          for app, client in (("one", CLIENT), ("two", OTHER))
          for kind, scope in (("read", "gizmo.read"), ("write", "gizmo.read gizmo.write"))}


class Held:
    """A tool that waits inside its call until released, noting how many calls ran at once and in what order."""

    def __init__(self, function):
        self.entered, self.release = threading.Semaphore(0), threading.Event()
        self.lock, self.running, self.most, self.order = threading.Lock(), 0, 0, []

        @functools.wraps(function)
        def call(owner, *args, **kwargs):
            with self.lock:
                self.running += 1
                self.most = max(self.most, self.running)
                self.order.append(kwargs.get("operation_id"))
            self.entered.release()
            try:
                if not self.release.wait(DEADLINE):
                    raise TimeoutError("never released")
                return function(owner, *args, **kwargs)
            finally:
                with self.lock:
                    self.running -= 1
        self.call = call

    async def reached(self, calls=1):
        for _ in range(calls):
            assert await asyncio.to_thread(self.entered.acquire, True, DEADLINE), "the call never started"


class ConcurrencyCase(GatewayCase):
    def hold(self, name):
        held = Held(getattr(core.Core, name))
        self.enterContext(patch.object(core.Core, name, held.call))
        self.addCleanup(held.release.set)
        return held

    def serve(self, tokens=TOKENS):
        def answer(request):
            return httpx.Response(200, json=tokens.get(dict(httpx.QueryParams(request.content.decode()))["token"],
                                                       {"active": False}))
        verifier = remote.IntrospectionVerifier(
            INTROSPECT, CLIENT, SECRET, issuer=ISSUER, resource_url=RESOURCE, owner_subject=claims()["sub"],
            allowed_clients=[CLIENT, OTHER], http=httpx.AsyncClient(transport=httpx.MockTransport(answer)))
        # built after hold(), which replaces the method a tool calls
        self.app = remote.build_app(self.root, resource_url=RESOURCE, issuer=ISSUER, verifier=verifier,
                                    servers=remote.build_servers(self.root), limiter=remote.RateLimiter(limit=10_000))
        return self.serving()

    async def ok(self, name, arguments, token):
        result = await self.call(name, arguments, token)
        self.assertFalse(result.get("isError", False), result)
        return result["structuredContent"]

    async def entity(self, operation, token="one-write", label="Fixture"):
        """Save an entity at the current revision, reading it again when another save got there first."""
        while True:
            revision = (await self.ok("discover", {}, token))["revision"]
            result = await self.call("capture_entity", self.entity_args(operation, label, revision), token)
            if not result.get("isError"):
                return result["structuredContent"]
            self.assertIn("revision", json.dumps(result).casefold())

    @staticmethod
    def entity_args(operation, label="Fixture", revision="fixture-stale"):
        return {"operation_id": operation, "label": label, "sources": ["https://example.invalid/a"],
                "expected_revision": revision}


class RemoteConcurrencyTests(ConcurrencyCase):
    """On a Git workspace, or with tools that touch no store."""

    async def test_protocol_and_sign_in_answer_while_a_tool_runs(self):
        held = self.hold("list_tasks")
        async with self.serve():
            slow = asyncio.create_task(self.ok("list_tasks", {}, "one-read"))
            await held.reached()
            async with asyncio.timeout(DEADLINE):
                self.assertEqual((await self.rpc("ping", token="one-read")).status_code, 200)
                self.assertIn("discover", await self.tools("two-write"))
                self.assertEqual((await self.rpc("ping", token="made-up")).status_code, 401)
                unknown = await self.call("capture_entity", {}, "one-read")
                self.assertEqual(unknown["content"][0]["text"], "Unknown tool; use tools/list.")
            self.assertFalse(slow.done())
            held.release.set()
            await slow

    async def test_reads_overlap_up_to_the_bound_and_not_beyond(self):
        self.enterContext(patch.object(remote, "is_postgres", return_value=True))
        held = self.hold("get_capture_skill")
        async with self.serve():
            calls = [asyncio.create_task(self.ok("get_capture_skill", {}, token))
                     for _ in range(remote.READ_THREADS) for token in ("one-read", "two-write")]
            await held.reached(remote.READ_THREADS)
            await self.rpc("ping", token="one-read")  # the others have had their turn to start
            self.assertEqual(held.running, remote.READ_THREADS)
            held.release.set()
            await asyncio.gather(*calls)
        self.assertEqual((held.most, held.running), (remote.READ_THREADS, 0))

    async def test_writes_of_every_client_run_one_at_a_time_in_arrival_order(self):
        held = self.hold("capture_entity")
        async with self.serve():
            calls = []
            for n in range(8):
                calls.append(asyncio.create_task(self.call(  # whether a stale save is refused doesn't matter here
                    "capture_entity", self.entity_args(f"fixture-op-{n}"), ("one-write", "two-write")[n % 2])))
                if n == 0:
                    await held.reached()
                await self.rpc("ping", token="one-read")  # this one is in line before the next arrives
            held.release.set()
            await asyncio.gather(*calls)
        self.assertEqual((held.most, held.order), (1, [f"fixture-op-{n}" for n in range(8)]))

    async def test_a_git_workspace_never_reads_during_a_save(self):
        held = self.hold("capture_entity")
        reading = self.hold("list_tasks")
        reading.release.set()
        async with self.serve():
            write = asyncio.create_task(self.call("capture_entity", self.entity_args("fixture-op"), "one-write"))
            await held.reached()
            read = asyncio.create_task(self.ok("list_tasks", {}, "two-read"))
            await self.rpc("ping", token="one-read")
            self.assertEqual(reading.order, [])
            held.release.set()
            await asyncio.gather(write, read)

    async def test_a_disconnected_clients_call_ends_and_frees_its_place(self):
        self.enterContext(patch.object(remote, "is_postgres", return_value=True))
        held = self.hold("get_capture_skill")
        async with self.serve():
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": "get_capture_skill", "arguments": {}}}).encode()
            scope = {"type": "http", "http_version": "1.1", "method": "POST", "path": "/mcp", "raw_path": b"/mcp",
                     "query_string": b"", "scheme": "http", "server": ("127.0.0.1", 8231), "client": ("127.0.0.1", 1),
                     "headers": [(b"host", b"127.0.0.1:8231"), (b"authorization", b"Bearer one-read"),
                                 (b"accept", b"application/json, text/event-stream"),
                                 (b"content-type", b"application/json")]}

            def dropped():
                messages = [{"type": "http.request", "body": body, "more_body": False}]

                async def receive():
                    return messages.pop() if messages else {"type": "http.disconnect"}

                async def send(_message):  # as uvicorn: what is sent after a disconnect goes nowhere
                    pass
                return self.app(dict(scope), receive, send)
            gone = [asyncio.create_task(dropped()) for _ in range(remote.READ_THREADS)]
            await held.reached(remote.READ_THREADS)
            async with asyncio.timeout(DEADLINE):  # every reading place is taken by clients that left
                self.assertEqual((await self.rpc("ping", token="two-read")).status_code, 200)
                await self.call("capture_entity", self.entity_args("fixture-op"), "two-write")  # saves have their own place
            held.release.set()
            await asyncio.wait_for(asyncio.gather(*gone), DEADLINE)
            await asyncio.gather(*(self.ok("get_capture_skill", {}, "two-read") for _ in range(8)))
        self.assertEqual(held.running, 0)

    async def test_overlapping_requests_keep_their_own_caller_session_and_metrics(self):
        self.enterContext(patch.object(remote, "is_postgres", return_value=True))
        rounds, seen = 10, []
        together = threading.Barrier(remote.READ_THREADS, timeout=DEADLINE)
        original = core.Core.get_capture_skill

        def context():
            return (provenance.CLIENT.get()["oauth_client"], id(read_session.CURRENT.get()),
                    request_metrics.CURRENT.get().request_id)

        @functools.wraps(original)
        def noting(owner, *args, **kwargs):
            before = context()
            together.wait()  # every place holds a request now
            request_metrics.count("fixture")
            together.wait()
            seen.append((before, context(), owner.writable, request_metrics.CURRENT.get().counts["fixture"]))
            return original(owner, *args, **kwargs)
        self.enterContext(patch.object(core.Core, "get_capture_skill", noting))
        async with self.serve():
            for number in range(rounds):  # the two clients, once with the same scope and once with different ones
                await asyncio.gather(self.ok("get_capture_skill", {}, "one-read"),
                                     self.ok("get_capture_skill", {}, ("two-read", "two-write")[number % 2]))
        self.assertEqual(len(seen), rounds * 2)
        for number in range(rounds):
            pair = seen[2 * number:2 * number + 2]
            self.assertTrue(all(before == after and counted == 1 for before, after, _, counted in pair), pair)
            self.assertEqual({(before[0], writable) for before, _, writable, _ in pair},
                             {(CLIENT, False), (OTHER, bool(number % 2))})
            self.assertEqual([len({before[n] for before, *_ in pair}) for n in (1, 2)], [2, 2])


class EvolutionPinTests(unittest.TestCase):
    def test_a_writes_core_pin_is_invisible_to_other_threads(self):
        import test_evolution
        case = test_evolution.EvolutionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        engine, found = case.e, {}

        def apply(state, _revision):
            found["writer"] = engine._core_pin is not None
            reader = threading.Thread(target=lambda: found.update(reader=engine._core_pin))
            reader.start()
            reader.join()
            return {}
        engine._write("fixture-pin", {"method": "fixture"}, case.rev(), apply)
        self.assertEqual(found, {"writer": True, "reader": None})
        self.assertIsNone(engine._core_pin)


if __name__ == "__main__":
    unittest.main()
