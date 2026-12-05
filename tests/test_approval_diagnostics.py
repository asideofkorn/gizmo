"""A fictional approval client for comparing event order with closed hosts."""

import asyncio
from dataclasses import dataclass
import json
import sys
import unittest

from test_tool_annotations import capture_args, core_fixture, session


@dataclass(frozen=True)
class Request:
    key: int
    tool: str
    arguments: dict
    conversation: int
    turn: int
    connection: int


class SyntheticApprovalClient:
    """Deterministic reference policy, not an implementation of a product host."""

    def __init__(self):
        self.events = []
        self.conversation = self.turn = self.connection = 0
        self.pending = {}
        self.dispatched = set()
        self.conversation_permissions = set()
        self.persistent_permission = False
        self.next_request = 1

    async def connect(self, client):
        self.client = client
        self.connection += 1
        self.annotations = {tool.name: tool.annotations for tool in (await client.list_tools()).tools}

    def start_turn(self, *, new_conversation=False):
        self.conversation += int(new_conversation)
        self.turn += 1

    def record(self, event, request, **metadata):
        self.events.append({
            "seq": len(self.events) + 1, "event": event, "request": request.key, "tool": request.tool,
            "conversation": request.conversation, "turn": request.turn, "connection": request.connection,
            "operation": request.arguments.get("operation_id"), **metadata,
        })

    async def request(self, tool, arguments):
        request = Request(self.next_request, tool, arguments, self.conversation, self.turn, self.connection)
        self.next_request += 1
        self.record("requested", request)
        if self.annotations[tool].readOnlyHint:
            return request, await self.dispatch(request, "read_policy")
        if self.persistent_permission or self.conversation in self.conversation_permissions:
            return request, await self.dispatch(request, "prior_permission")
        self.pending[request.key] = request
        self.record("approval_prompted", request)
        return request, None

    async def approve(self, request, scope):
        self.record("approval_response", request, scope=scope, active_turn=self.turn,
                    active_connection=self.connection)
        if request.key in self.dispatched:
            self.record("duplicate_response", request)
            return None
        if (request.key not in self.pending or request.turn != self.turn
                or request.connection != self.connection):
            self.pending.pop(request.key, None)
            self.record("stale_response", request)
            return None

        self.pending.pop(request.key)
        if scope == "conversation":
            self.conversation_permissions.add(request.conversation)
        if scope == "persistent":
            self.persistent_permission = True
        self.record("approval_accepted", request, scope=scope)
        return await self.dispatch(request, scope)

    def cancel(self, request):
        self.pending.pop(request.key)
        self.record("cancelled", request)

    async def dispatch(self, request, authorization):
        self.dispatched.add(request.key)
        self.record("dispatched", request, authorization=authorization)
        result = await self.client.call_tool(request.tool, request.arguments)
        self.record("mcp_result", request, error=bool(result.isError))
        return result

    def events_for(self, request):
        return [item["event"] for item in self.events if item["request"] == request.key]


class ApprovalDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root, self.stderr = core_fixture(self)

    async def discovery(self, fixture):
        requested, result = await fixture.request("discover", {})
        self.assertFalse(result.isError, result.content)
        self.assertEqual(fixture.events_for(requested), ["requested", "dispatched", "mcp_result"])
        return result.structuredContent["revision"]

    async def verify_capture(self, fixture, request, result, client):
        self.assertFalse(result.isError, result.content)
        receipt = result.structuredContent
        self.assertEqual(receipt["operation_id"], request.arguments["operation_id"])
        source = receipt["result"]["source_id"]
        readback = await client.call_tool("get_context", {"domain": "inputs", "query": source})
        self.assertFalse(readback.isError, readback.content)
        matches = readback.structuredContent["matches"]
        self.assertEqual([row["source_id"] for row in matches], [source])
        self.assertEqual(matches[0]["revision"], receipt["revision"])
        fixture.record("commit_verified", request, matches=len(matches))
        fixture.record("client_acknowledged", request)
        return receipt["revision"]

    async def test_scope_and_resumption_are_separate_observations(self):
        fixture = SyntheticApprovalClient()
        async with session(self.root, ("--write",), stderr=self.stderr) as client:
            await fixture.connect(client)
            fixture.start_turn(new_conversation=True)
            revision = await self.discovery(fixture)
            lookup, result = await fixture.request("get_context", {"query": "observatory", "domain": "inputs"})
            self.assertFalse(result.isError, result.content)
            self.assertNotIn("approval_prompted", fixture.events_for(lookup))
            once, waiting = await fixture.request("capture_input", capture_args(revision, "fixture-once"))
            self.assertIsNone(waiting)
            revision_after_wait = await self.discovery(fixture)
            self.assertEqual(revision_after_wait, revision)

            accepted, repeated = await asyncio.gather(fixture.approve(once, "once"),
                                                      fixture.approve(once, "once"))
            self.assertIsNone(repeated)
            revision = await self.verify_capture(fixture, once, accepted, client)
            events = fixture.events_for(once)
            self.assertEqual(events.count("dispatched"), 1)
            self.assertIn("duplicate_response", events)
            self.assertLess(events.index("approval_accepted"), events.index("dispatched"))
            self.assertLess(events.index("mcp_result"), events.index("client_acknowledged"))

            conversation, waiting = await fixture.request("capture_input", capture_args(revision, "fixture-conv"))
            self.assertIsNone(waiting)
            accepted = await fixture.approve(conversation, "conversation")
            revision = await self.verify_capture(fixture, conversation, accepted, client)
            fixture.start_turn()
            same_conversation, result = await fixture.request(
                "capture_input", capture_args(revision, "fixture-conv-reuse"))
            revision = await self.verify_capture(fixture, same_conversation, result, client)
            self.assertNotIn("approval_prompted", fixture.events_for(same_conversation))

            fixture.start_turn(new_conversation=True)
            persistent, waiting = await fixture.request(
                "capture_input", capture_args(revision, "fixture-persist"))
            self.assertIsNone(waiting)
            accepted = await fixture.approve(persistent, "persistent")
            revision = await self.verify_capture(fixture, persistent, accepted, client)

        async with session(self.root, ("--write",), stderr=self.stderr) as client:
            await fixture.connect(client)
            fixture.start_turn(new_conversation=True)
            different_tool, result = await fixture.request("capture_observation", {
                "operation_id": "fixture-persist-reuse", "expected_revision": revision,
                "domain": "general", "subject": "Fictional observatory", "text": "Fixture observation",
                "sources": [accepted.structuredContent["result"]["source_id"]],
            })
            self.assertFalse(result.isError, result.content)
            self.assertNotIn("approval_prompted", fixture.events_for(different_tool))
            self.assertEqual([item["seq"] for item in fixture.events], list(range(1, len(fixture.events) + 1)))
        self.trace("scopes", fixture)

    async def test_stale_and_cancelled_requests_never_dispatch_or_grant_permission(self):
        fixture = SyntheticApprovalClient()
        async with session(self.root, ("--write",), stderr=self.stderr) as client:
            await fixture.connect(client)
            fixture.start_turn(new_conversation=True)
            revision = await self.discovery(fixture)
            obsolete, _ = await fixture.request("capture_input", capture_args(revision, "fixture-obsolete"))
            fixture.start_turn()
            self.assertIsNone(await fixture.approve(obsolete, "persistent"))
            cancelled, _ = await fixture.request("capture_input", capture_args(revision, "fixture-cancelled"))
            fixture.cancel(cancelled)
            self.assertIsNone(await fixture.approve(cancelled, "persistent"))
            disconnected, _ = await fixture.request(
                "capture_input", capture_args(revision, "fixture-disconnected"))

        async with session(self.root, ("--write",), stderr=self.stderr) as client:
            await fixture.connect(client)
            current, waiting = await fixture.request("capture_input", capture_args(revision, "fixture-current"))
            self.assertIsNone(waiting)
            self.assertIsNone(await fixture.approve(disconnected, "persistent"))
            for stale in (obsolete, cancelled, disconnected):
                events = fixture.events_for(stale)
                self.assertIn("stale_response", events)
                self.assertNotIn("dispatched", events)
                self.assertNotIn("approval_accepted", events)
            self.assertFalse(fixture.persistent_permission)
            self.assertEqual(await self.discovery(fixture), revision)
            accepted = await fixture.approve(current, "once")
            await self.verify_capture(fixture, current, accepted, client)
        self.trace("stale", fixture)

    @staticmethod
    def trace(case, fixture):
        if __name__ == "__main__":
            print(json.dumps({"scope": "synthetic_reference_client", "case": case, "events": fixture.events}))


if __name__ == "__main__":
    unittest.main(module=__name__, argv=[sys.argv[0], "ApprovalDiagnosticTests"])
