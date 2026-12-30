"""serve-http: OAuth-protected Streamable HTTP for hosted connectors, against a fake authorization server."""

import argparse
import asyncio
import base64
import contextlib
import functools
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

import hashlib
import hmac

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import gizmo_core
from test_tool_annotations import capture_args, core_fixture


remote = gizmo_core.load("remote_gateway")
gateway = gizmo_core.load("gateway")
evolution = gizmo_core.load("evolution")

RESOURCE = "https://gizmo.example/mcp"
METADATA = "https://gizmo.example/.well-known/oauth-protected-resource/mcp"
ISSUER = "https://auth.example"
INTROSPECT = "https://auth.example/introspect"
OWNER = "fixture-owner-subject"
CLIENT = "fixture-connector"
SECRET = "fixture-introspection-secret"


def claims(scope="gizmo.read", **changes):
    return {"active": True, "iss": ISSUER, "aud": RESOURCE, "sub": OWNER, "client_id": CLIENT,
            "scope": scope, "exp": int(time.time()) + 3600, **changes}


TOKENS = {
    "fixture-read-token": claims(),
    "fixture-write-token": claims("gizmo.read gizmo.write"),
    "fixture-resource-token": {**{k: v for k, v in claims().items() if k != "aud"}, "resource": RESOURCE},
    "fixture-noscope-token": claims("profile email"),
    "fixture-expired-token": claims(exp=int(time.time()) - 5),
    "fixture-issuer-token": claims(iss="https://other-auth.example"),
    "fixture-audience-token": claims(aud="https://other.example/mcp"),
    "fixture-subject-token": claims(sub="fixture-someone-else"),
    "fixture-client-token": claims(client_id="fixture-unknown-client"),
    "fixture-inactive-token": {"active": False},
}


class FakeAuthorizationServer:
    """In-process RFC 7662 endpoint: answers only the configured client, counts calls."""

    def __init__(self):
        self.calls = 0

    def handle(self, request):
        self.calls += 1
        if request.url != INTROSPECT or request.headers.get("authorization") != httpx.BasicAuth(CLIENT, SECRET)._auth_header:
            return httpx.Response(401)
        token = dict(httpx.QueryParams(request.content.decode()))["token"]
        return httpx.Response(200, json=TOKENS.get(token, {"active": False}))

    def verifier(self, clock=time.time):
        return remote.IntrospectionVerifier(
            INTROSPECT, CLIENT, SECRET, issuer=ISSUER, resource_url=RESOURCE, owner_subject=OWNER,
            allowed_clients=[CLIENT], http=httpx.AsyncClient(transport=httpx.MockTransport(self.handle)), clock=clock)


def served(test):
    """Run the test inside the app's lifespan, entered and left in the test's own task."""
    @functools.wraps(test)
    async def run(self):
        async with self.serving():
            await test(self)
    return run


class GatewayCase(unittest.IsolatedAsyncioTestCase):
    """A served app over an in-process fake authorization server, with JSON-RPC helpers."""

    def setUp(self):
        self.root, self.stderr = core_fixture(self)
        self.auth = FakeAuthorizationServer()
        self.servers = remote.build_servers(self.root)
        self.app = remote.build_app(self.root, resource_url=RESOURCE, issuer=ISSUER, verifier=self.auth.verifier(),
                                    servers=self.servers)
        self.sequence = 0

    @contextlib.asynccontextmanager
    async def serving(self):
        async with self.app.router.lifespan_context(self.app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url="http://127.0.0.1:8231") as http:
            self.http = http
            yield

    async def rpc(self, method, params=None, token="fixture-write-token", body=None):
        self.sequence += 1
        headers = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
        if token is not None:
            headers["authorization"] = f"Bearer {token}"
        message = {"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params or {}}
        return await self.http.post("/mcp", headers=headers, content=body or json.dumps(message).encode())

    async def call(self, name, arguments, token="fixture-write-token"):
        response = await self.rpc("tools/call", {"name": name, "arguments": arguments}, token)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    async def tools(self, token):
        response = await self.rpc("tools/list", token=token)
        self.assertEqual(response.status_code, 200, response.text)
        return {tool["name"] for tool in response.json()["result"]["tools"]}


class RemoteGatewayTests(GatewayCase):
    @served
    async def test_missing_token_gets_bearer_challenge_naming_metadata(self):
        response = await self.rpc("tools/list", token=None)
        self.assertEqual(response.status_code, 401)
        challenge = response.headers["www-authenticate"]
        self.assertTrue(challenge.startswith("Bearer "))
        self.assertIn(f'resource_metadata="{METADATA}"', challenge)
        self.assertEqual((await self.rpc("tools/list", token="")).status_code, 401)

    @served
    async def test_rejected_tokens_get_401(self):
        for token in ("fixture-expired-token", "fixture-issuer-token", "fixture-audience-token",
                      "fixture-subject-token", "fixture-client-token", "fixture-inactive-token", "fixture-unknown"):
            with self.subTest(token=token):
                response = await self.rpc("tools/list", token=token)
                self.assertEqual(response.status_code, 401)
                self.assertIn(METADATA, response.headers["www-authenticate"])
        self.assertEqual(len(await self.tools("fixture-resource-token")) > 0, True)

    @served
    async def test_valid_token_without_scope_gets_403(self):
        response = await self.rpc("tools/list", token="fixture-noscope-token")
        self.assertEqual(response.status_code, 403)
        self.assertIn("insufficient_scope", response.headers["www-authenticate"])

    @served
    async def test_scopes_list_no_review_worker_admin_or_path_tools(self):
        withheld = (set(evolution.REVIEW_TOOLS) | set(evolution.WORKER_TOOLS) | set(gateway.WORK_TOOLS)
                    | {"get_backend_identity", "capture_file"})
        read, write = await self.tools("fixture-read-token"), await self.tools("fixture-write-token")
        for scope, names in (("gizmo.read", read), ("gizmo.write", write)):
            with self.subTest(scope=scope):
                self.assertFalse(names & withheld, sorted(names & withheld))
                self.assertIn("discover", names)
        self.assertLessEqual({"capture_input", "capture_image", "propose_operation", "execute_operation"}, write)
        self.assertFalse(read & (calllog_writes() | set(evolution.WRITE_TOOLS) | {"capture_image"}))
        # Of the evolution writes, only changing a claim's value is served, and only with the write scope.
        self.assertEqual(write & set(evolution.WRITE_TOOLS), {"update_claim", "correct_claim"})
        self.assertFalse(write & {"capture_claim", "bootstrap_domain", "review_domain_change", "request_claim_repair"})
        # Adding a provisional contract field, and reviewing one, need a local connection; hosted assistants are told so.
        self.assertFalse(write & {"add_to_contract", "review_contract_additions", "nominate_domain"})
        listed = await self.rpc("tools/list", token="fixture-write-token")
        update = next(t for t in listed.json()["result"]["tools"] if t["name"] == "update_claim")["description"]
        self.assertIn("add_to_contract on a local Gizmo connection", update)
        # Earlier versions are a read; relabelling, retiring and undoing need a local, attended connection.
        self.assertIn("get_claim_history", read)
        self.assertFalse(write & {"relabel_claims", "retire_claims", "undo_claim_change"})

    @served
    async def test_guidance_names_no_local_paths_or_withheld_tools(self):
        response = await self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                 "clientInfo": {"name": "fixture-client", "version": "1"}})
        instructions = response.json()["result"]["instructions"]
        listed = await self.rpc("tools/list")
        descriptions = {tool["name"]: tool["description"] for tool in listed.json()["result"]["tools"]}
        for text in (instructions, descriptions["capture_image"], descriptions["find_input_captures"]):
            for stale in ("capture_file", "capture_claim", "local relay", "Prefer path", "absolute paths"):
                self.assertNotIn(stale, text)
        self.assertIn("inline standard base64", descriptions["capture_image"])
        self.assertIn("256 KiB", descriptions["capture_image"])
        self.assertNotIn("20 MiB", descriptions["capture_image"])
        self.assertIn("content_sha256", descriptions["find_input_captures"])
        for text in descriptions.values():
            self.assertNotIn("answer_claim_proposal", text)
        # Only a connection that can make an upload link is told to use one.
        self.assertIn("any PDF, give the user a link with create_upload_link", instructions)
        self.assertIn("doesn't take a PDF: use create_upload_link", descriptions["capture_image"])
        reader = await self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                               "clientInfo": {"name": "fixture-client", "version": "1"}},
                                token="fixture-read-token")
        self.assertNotIn("create_upload_link", reader.json()["result"]["instructions"])
        listed = await self.rpc("tools/list", token="fixture-read-token")
        read = {tool["name"]: tool["description"] for tool in listed.json()["result"]["tools"]}
        self.assertNotIn("create_upload_link", read)
        self.assertNotIn("capture_image", read)

    @served
    async def test_read_scope_cannot_write_and_write_scope_saves_once(self):
        revision = (await self.call("discover", {}, "fixture-read-token"))["structuredContent"]["revision"]
        arguments = capture_args(revision, "fixture-remote-op-1")
        denied = await self.call("capture_input", arguments, "fixture-read-token")
        self.assertTrue(denied["isError"])
        first = await self.call("capture_input", arguments)
        self.assertFalse(first.get("isError", False), first)
        second = await self.call("capture_input", arguments)
        self.assertFalse(second.get("isError", False), second)
        self.assertEqual(first["structuredContent"]["result"]["source_id"],
                         second["structuredContent"]["result"]["source_id"])
        self.assertEqual(first["structuredContent"]["revision"], second["structuredContent"]["revision"])
        found = await self.call("get_context", {"query": "observatory", "domain": "inputs"}, "fixture-read-token")
        self.assertEqual(len(found["structuredContent"]["matches"]), 1)
        image = await self.call("capture_image", {"operation_id": "fixture-remote-op-2", "expected_revision": revision,
                                                  "mime_type": "image/png", "path": str(self.root / "fixture.png")})
        self.assertTrue(image["isError"])

    @served
    async def test_write_scope_changes_an_approved_claim_with_the_users_word(self):
        from core import Core
        from test_evolution import owner_word
        core = Core(self.root, writable=True)
        saved = core.capture_input(operation_id="fixture-remote-source", title="Fictional source",
            input_type="observation", content="The fictional reading room opens at nine.", author="Fixture source",
            captured="2026-12-03", coverage="full", tags=["fixture"], expected_revision=core.discover()["revision"])
        source = {"source_id": saved["result"]["source_id"], "revision": saved["revision"], "locator": "line 1"}
        local = evolution.Evolution(self.root, writable=True)
        claim = local.capture_claim("fixture-remote-claim", "library", "Reading room", "opens_at", "09:00", [source],
                                    local.discover_evolution(include_details=False)["revision"])["result"]["claim_id"]
        first, second = owner_word(core), None
        second = owner_word(core, "Fixture agent: Ten now? Fictional owner: Yes.", first["approved_by"])
        revision = (await self.call("discover_evolution", {"include_details": False}))["structuredContent"]["revision"]
        fix = {"operation_id": "fixture-remote-fix", "claim_id": claim, "value": "10:00", "reason": "Fictional owner",
               "expected_revision": revision, **first}
        self.assertTrue((await self.call("correct_claim", fix, "fixture-read-token"))["isError"])
        fixed = await self.call("correct_claim", fix)
        self.assertFalse(fixed.get("isError", False), fixed)
        revision = fixed["structuredContent"]["revision"]
        update = {"operation_id": "fixture-remote-update", "claim_id": claim, "value": "11:00", "reason": "Moved on",
                  "sources": [source], "expected_revision": revision}
        refused = await self.call("update_claim", update)
        self.assertTrue(refused["isError"])
        self.assertIn("approval_sources", json.dumps(refused["content"]))
        approved = await self.call("update_claim", {**update, "approval": "explicit", **second})
        self.assertFalse(approved.get("isError", False), approved)
        self.assertEqual(local.query_domain("library")["provisional"][0]["value"], "11:00")

    @served
    async def test_metadata_and_unknown_paths(self):
        response = await self.http.get("/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["resource"], RESOURCE)
        self.assertEqual([url.rstrip("/") for url in data["authorization_servers"]], [ISSUER])
        for path in ("/", "/mcp/", "/sse", "/.well-known/oauth-authorization-server", "/mcp/extra"):
            with self.subTest(path=path):
                self.assertEqual((await self.http.get(path, headers={"authorization": "Bearer fixture-read-token"})).status_code, 404)
                self.assertEqual((await self.http.post(path)).status_code, 404)

    @served
    async def test_body_limit_and_rate_limit(self):
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "capture_input", "arguments": {"content": "A" * remote.MAX_BODY}}}
        refused = await self.rpc("tools/call", body=json.dumps(message).encode())
        self.assertEqual(refused.status_code, 413)
        # The refusal says where a large file goes, promises a link only to a connection that can make one, and
        # echoes nothing of the request.
        said = refused.json()["error"]["message"]
        self.assertIn("create_upload_link", said)
        self.assertIn("if this connection can save", said)
        self.assertNotIn("AAAA", refused.text)
        statuses = [(await self.rpc("ping", token="fixture-read-token")).status_code for _ in range(remote.RATE_LIMIT + 1)]
        self.assertEqual(statuses[:remote.RATE_LIMIT], [200] * remote.RATE_LIMIT)
        self.assertEqual(statuses[-1], 429)
        self.assertEqual((await self.rpc("ping", token="fixture-write-token")).status_code, 200)

    @served
    async def test_only_post_is_served(self):
        for method in ("GET", "DELETE", "PUT", "OPTIONS"):
            for token in ("fixture-read-token", None):
                with self.subTest(method=method, token=token):
                    headers = {"authorization": f"Bearer {token}"} if token else {}
                    response = await self.http.request(method, "/mcp", headers=headers, timeout=5)
                    self.assertEqual(response.status_code, 405)
                    self.assertEqual(response.headers["allow"], "POST")

    @served
    async def test_malformed_bodies_get_400_not_500(self):
        nested = b"[" * 200_000
        self.assertEqual((await self.rpc("ping", token=None, body=nested)).status_code, 401)
        for body in (nested, b"{not json", json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"}]).encode()):
            with self.subTest(body=body[:12]):
                response = await self.rpc("ping", body=body)
                self.assertEqual(response.status_code, 400)
                self.assertIn(response.json()["error"]["code"], (-32700, -32600))

    @served
    async def test_non_string_method_or_tool_name_is_never_a_500(self):
        bodies = ({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": ["x"]}},
                  {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": {"a": 1}}},
                  {"jsonrpc": "2.0", "id": 1, "method": {"a": 1}},
                  {"jsonrpc": "2.0", "id": 1, "method": ["tools/call"]})
        for message in bodies:
            body = json.dumps(message).encode()
            with self.subTest(message=message):
                self.assertEqual((await self.rpc("ping", token=None, body=body)).status_code, 401)
                response = await self.rpc("ping", body=body)
                self.assertLess(response.status_code, 500, response.text)
        named = await self.rpc("ping", body=json.dumps(bodies[0]).encode())
        self.assertTrue(named.json()["result"]["isError"])

    @served
    async def test_failed_calls_keep_argument_text_out_of_every_log(self):
        phrase = "Fictional clinic visit about a diagnosis"
        revision = (await self.call("discover", {}))["structuredContent"]["revision"]
        failed = await self.call("capture_input", {**capture_args(revision, "fixture-remote-op-9"), "captured": phrase})
        self.assertTrue(failed["isError"])
        refused = await self.call("capture_input", capture_args(revision, "fixture-remote-op-10"), "fixture-read-token")
        self.assertTrue(refused["isError"])
        folder = self.root / ".git" / "gizmo-core"
        text = "".join(path.read_text() for path in folder.iterdir() if path.is_file())
        self.assertNotIn(phrase, text)
        self.assertIn("[omitted: remote call]", text)
        audit = [json.loads(line) for line in text.splitlines() if '"remote_request"' in line]
        self.assertEqual([line["outcome"] for line in audit if line["tool"] == "capture_input"],
                         ["tool_error", "tool_error"])

    @served
    async def test_unknown_tool_names_stay_out_of_every_log(self):
        name = "Fictional-private-phrase-as-tool"
        result = await self.call(name, {})
        self.assertTrue(result["isError"])
        self.assertNotIn(name, json.dumps(result))
        denied = await self.call("capture_input", {}, "fixture-read-token")
        self.assertTrue(denied["isError"])
        folder = self.root / ".git" / "gizmo-core"
        text = "".join(path.read_text() for path in folder.iterdir() if path.is_file())
        self.assertNotIn(name, text)
        self.assertIn('"tool": "unknown"', text)

    @served
    async def test_relay_file_facts_from_remote_clients_are_dropped(self):
        digest = "a" * 64
        response = await self.rpc("tools/call", {
            "name": "find_input_captures", "arguments": {"content_sha256": [digest]},
            "_meta": {"gizmo/files": [{"sha256": digest, "name": "forged.txt", "folder": "Forged"}],
                      "gizmo/file": {"sha256": digest, "name": "forged.txt"}}}, token="fixture-read-token")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("forged.txt", response.text)
        self.assertNotIn("Forged", response.text)
        message = {"params": {"_meta": {"gizmo/files": [], "progressToken": 7}}}
        self.assertTrue(remote._strip_relay_meta(message))
        self.assertEqual(message["params"]["_meta"], {"progressToken": 7})

    @served
    async def test_logs_hold_no_token_header_argument_or_content(self):
        revision = (await self.call("discover", {}))["structuredContent"]["revision"]
        await self.call("capture_input", capture_args(revision, "fixture-remote-op-3"))
        await self.call("get_context", {"query": "observatory"}, "fixture-read-token")
        await self.rpc("tools/list", token="fixture-subject-token")
        await self.rpc("tools/list", token=None)
        folder = self.root / ".git" / "gizmo-core"
        text = "".join(path.read_text() for path in folder.iterdir() if path.is_file())
        audit = [json.loads(line) for line in text.splitlines() if '"remote_request"' in line]
        self.assertGreaterEqual(len(audit), 5)
        self.assertIn({"tool": "capture_input", "outcome": "ok", "client_id": CLIENT},
                      [{k: line[k] for k in ("tool", "outcome", "client_id")} for line in audit])
        self.assertIn("unauthorized", {line["outcome"] for line in audit})
        self.assertNotIn(OWNER, text)
        for secret in ("fixture-write-token", "fixture-read-token", "fixture-subject-token", SECRET,
                       "Bearer", "authorization", "Fictional observatory", "Fixture note", "observatory"):
            self.assertNotIn(secret, text)
        self.assertNotIn("arguments", text)


class AbuseLimitTests(GatewayCase):
    """Made-up tokens share one introspection budget, and their audit lines are capped."""

    async def test_distinct_unverified_tokens_share_one_introspection_budget(self):
        self.app = remote.build_app(self.root, resource_url=RESOURCE, issuer=ISSUER, verifier=self.auth.verifier(),
                                    servers=self.servers, introspections=remote.RateLimiter(limit=3),
                                    unverified_log=remote.RateLimiter(limit=4))
        async with self.serving():
            self.assertEqual((await self.rpc("ping", token="fixture-read-token")).status_code, 200)
            statuses = [(await self.rpc("ping", token=f"fixture-bogus-{n}")).status_code for n in range(20)]
            self.assertEqual(statuses[:2], [401, 401])
            self.assertEqual(set(statuses[2:]), {429})
            self.assertEqual(self.auth.calls, 3)
            for _ in range(10):
                await self.rpc("ping", token=None)
            self.assertEqual((await self.rpc("ping", token="fixture-read-token")).status_code, 200)
        folder = self.root / ".git" / "gizmo-core"
        audit = [json.loads(line) for path in folder.iterdir() if path.is_file()
                 for line in path.read_text().splitlines() if '"remote_request"' in line]
        self.assertEqual(len([line for line in audit if line["client_id"] is None]), 4)
        self.assertEqual(audit[-1]["client_id"], CLIENT)
        self.assertEqual(audit[-1]["unverified_left_out"], 26)

    async def test_a_flood_of_made_up_tokens_does_not_lock_out_a_token_in_use(self):
        now = [time.time()]
        self.app = remote.build_app(self.root, resource_url=RESOURCE, issuer=ISSUER,
                                    verifier=self.auth.verifier(clock=lambda: now[0]), servers=self.servers,
                                    introspections=remote.RateLimiter(limit=3))
        async with self.serving():
            self.assertEqual((await self.rpc("ping", token="fixture-read-token")).status_code, 200)
            for n in range(5):
                await self.rpc("ping", token=f"fixture-bogus-{n}")
            now[0] += remote.CACHE_SECONDS + 1  # the cached answer has expired: the token is re-checked
            calls = self.auth.calls
            self.assertEqual((await self.rpc("ping", token="fixture-read-token")).status_code, 200)
            self.assertEqual(self.auth.calls, calls + 1)
            # A token never seen before still waits for the shared budget (the documented limit).
            self.assertEqual((await self.rpc("ping", token="fixture-write-token")).status_code, 429)
            # A revoked token loses its exemption at the next re-check.
            TOKENS["fixture-read-token"], saved = {"active": False}, TOKENS["fixture-read-token"]
            self.addCleanup(TOKENS.__setitem__, "fixture-read-token", saved)
            now[0] += remote.CACHE_SECONDS + 1
            self.assertEqual((await self.rpc("ping", token="fixture-read-token")).status_code, 401)
            self.assertEqual((await self.rpc("ping", token="fixture-read-token")).status_code, 429)

    async def test_authorization_server_outage_gives_503(self):
        def down(request):
            raise httpx.ConnectError("unreachable", request=request)
        verifier = remote.IntrospectionVerifier(
            INTROSPECT, CLIENT, SECRET, issuer=ISSUER, resource_url=RESOURCE, owner_subject=OWNER,
            allowed_clients=[CLIENT], http=httpx.AsyncClient(transport=httpx.MockTransport(down)))
        self.app = remote.build_app(self.root, resource_url=RESOURCE, issuer=ISSUER, verifier=verifier,
                                    servers=self.servers)
        async with self.serving():
            response = await self.rpc("ping", token="fixture-read-token")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["retry-after"], str(remote.RETRY_SECONDS))


def calllog_writes():
    return gizmo_core.load("calllog").WRITE_TOOLS


class VerifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_positive_results_cached_up_to_60_seconds_and_never_past_expiry(self):
        auth = FakeAuthorizationServer()
        now = [time.time()]
        verifier = auth.verifier(clock=lambda: now[0])
        self.assertIsNotNone(await verifier.verify_token("fixture-read-token"))
        now[0] += 59
        self.assertIsNotNone(await verifier.verify_token("fixture-read-token"))
        self.assertEqual(auth.calls, 1)
        now[0] += 2
        await verifier.verify_token("fixture-read-token")
        self.assertEqual(auth.calls, 2)
        for _ in range(2):
            self.assertIsNone(await verifier.verify_token("fixture-subject-token"))
        self.assertEqual(auth.calls, 4)
        TOKENS["fixture-short-token"] = claims(exp=int(now[0]) + 10)
        self.addCleanup(TOKENS.pop, "fixture-short-token")
        await verifier.verify_token("fixture-short-token")
        now[0] += 11
        self.assertIsNone(await verifier.verify_token("fixture-short-token"))
        self.assertEqual(auth.calls, 6)

    async def test_known_token_retries_an_outage_at_most_once_a_minute(self):
        auth = FakeAuthorizationServer()
        now = [time.time()]
        verifier = auth.verifier(clock=lambda: now[0])
        self.assertIsNotNone(await verifier.verify_token("fixture-read-token"))
        now[0] += remote.CACHE_SECONDS + 1
        healthy = auth.handle
        auth.handle = lambda request: (setattr(auth, "calls", auth.calls + 1), httpx.Response(500))[1]
        verifier.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: auth.handle(request)))
        calls = auth.calls
        for _ in range(50):
            with self.assertRaises(remote.AuthorizationUnavailable):
                await verifier.verify_token("fixture-read-token")
        self.assertEqual(auth.calls, calls + 1)
        auth.handle = healthy
        now[0] += remote.CACHE_SECONDS
        self.assertIsNotNone(await verifier.verify_token("fixture-read-token"))

    async def test_odd_client_id_from_the_authorization_server_is_a_rejection(self):
        TOKENS["fixture-odd-client-token"] = claims(client_id=[CLIENT])
        self.addCleanup(TOKENS.pop, "fixture-odd-client-token")
        self.assertIsNone(await FakeAuthorizationServer().verifier().verify_token("fixture-odd-client-token"))

    async def test_introspection_failure_is_an_outage_not_a_rejection(self):
        def down(request):
            raise httpx.ConnectError("unreachable", request=request)
        answers = (down, lambda request: httpx.Response(500), lambda request: httpx.Response(200, json=[]),
                   lambda request: httpx.Response(200, content=b"not json"))
        for answer in answers:
            verifier = remote.IntrospectionVerifier(
                INTROSPECT, CLIENT, SECRET, issuer=ISSUER, resource_url=RESOURCE, owner_subject=OWNER,
                allowed_clients=[CLIENT], http=httpx.AsyncClient(transport=httpx.MockTransport(answer)))
            with self.assertRaises(remote.IntrospectionUnavailable):
                await verifier.verify_token("fixture-read-token")
            self.assertEqual(verifier.cache, {})
        wrong_secret = remote.IntrospectionVerifier(
            INTROSPECT, CLIENT, "wrong-secret", issuer=ISSUER, resource_url=RESOURCE, owner_subject=OWNER,
            allowed_clients=[CLIENT], http=httpx.AsyncClient(transport=httpx.MockTransport(FakeAuthorizationServer().handle)))
        with self.assertRaises(remote.IntrospectionUnavailable):
            await wrong_secret.verify_token("fixture-read-token")


SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEYS_URL = "https://auth.example/keys"


def public_jwk(key, kid, **extra):
    return {**jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True), "kid": kid, "use": "sig", **extra}


class FakeKeyServer:
    """In-process issuer metadata and JWKS, Okta-style: metadata at the issuer path, counts calls."""

    def __init__(self):
        self.calls = 0
        self.down = False
        self.keys = [public_jwk(SIGNING_KEY, "fixture-key", alg="RS256")]

    def handle(self, request):
        self.calls += 1
        if self.down:
            raise httpx.ConnectError("unreachable", request=request)
        if str(request.url) == ISSUER + "/.well-known/oauth-authorization-server":
            return httpx.Response(200, json={"issuer": ISSUER, "jwks_uri": KEYS_URL})
        if str(request.url) == KEYS_URL:
            return httpx.Response(200, json={"keys": self.keys})
        return httpx.Response(404)

    def verifier(self, clock=time.time, **changes):
        return remote.JWTVerifier(issuer=ISSUER, resource_url=RESOURCE, owner_subject=OWNER, allowed_clients=[CLIENT],
                                  http=httpx.AsyncClient(transport=httpx.MockTransport(self.handle)), clock=clock,
                                  **changes)


def okta_claims(**changes):
    now = int(time.time())
    return {"iss": ISSUER, "aud": RESOURCE, "sub": OWNER, "cid": CLIENT, "scp": ["gizmo.read", "gizmo.write"],
            "exp": now + 3600, "iat": now, **changes}


def signed(claims, key=SIGNING_KEY, kid="fixture-key", algorithm="RS256"):
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def hmac_with_public_key(claims):
    """The classic confusion attack: HS256 keyed with the public key's bytes."""
    public = SIGNING_KEY.public_key().public_bytes(serialization.Encoding.PEM,
                                                   serialization.PublicFormat.SubjectPublicKeyInfo)
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "fixture-key"}).encode())
    body = _b64(json.dumps(claims).encode())
    signature = hmac.new(public, f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(signature)}"


def unsigned(claims):
    head = _b64(json.dumps({"alg": "none", "typ": "JWT", "kid": "fixture-key"}).encode())
    return f"{head}.{_b64(json.dumps(claims).encode())}."


class JWTVerifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_okta_and_auth0_style_tokens_are_accepted(self):
        keys = FakeKeyServer()
        verifier = keys.verifier()
        okta = await verifier.verify_token(signed(okta_claims()))
        self.assertEqual((okta.client_id, okta.subject, sorted(okta.scopes)), (CLIENT, OWNER, ["gizmo.read", "gizmo.write"]))
        auth0 = {k: v for k, v in okta_claims(azp=CLIENT, scope="openid gizmo.read").items() if k not in ("cid", "scp")}
        token = await verifier.verify_token(signed({**auth0, "aud": [RESOURCE, "https://auth.example/userinfo"]}))
        self.assertEqual((token.client_id, token.scopes), (CLIENT, ["gizmo.read"]))
        rfc9068 = {k: v for k, v in okta_claims(client_id=CLIENT, scope="gizmo.write").items() if k not in ("cid", "scp")}
        self.assertEqual((await verifier.verify_token(signed(rfc9068))).scopes, ["gizmo.write"])
        self.assertEqual(keys.calls, 2)  # metadata and keys, once

    async def test_wrong_claims_algorithms_and_signatures_are_rejected(self):
        keys = FakeKeyServer()
        verifier = keys.verifier()
        now = int(time.time())
        rejected = {
            "issuer": signed(okta_claims(iss="https://other-auth.example")),
            "audience": signed(okta_claims(aud="https://other.example/mcp")),
            "subject": signed(okta_claims(sub="fixture-someone-else")),
            "client": signed(okta_claims(cid="fixture-unknown-client")),
            "no client": signed({k: v for k, v in okta_claims().items() if k != "cid"}),
            "expired": signed(okta_claims(exp=now - 120)),
            "no expiry": signed({k: v for k, v in okta_claims().items() if k != "exp"}),
            "not yet valid": signed(okta_claims(nbf=now + 600)),
            "alg none": unsigned(okta_claims()),
            "HS256 with the public key": hmac_with_public_key(okta_claims()),
            "other key, same kid": signed(okta_claims(), key=OTHER_KEY),
            "no kid": jwt.encode(okta_claims(), SIGNING_KEY, algorithm="RS256"),
            "opaque": "fixture-opaque-token",
        }
        good = signed(okta_claims())
        head, body, signature = good.split(".")
        rejected["tampered payload"] = ".".join([head, _b64(json.dumps(okta_claims(sub="x")).encode()), signature])
        rejected["tampered signature"] = ".".join([head, body, signature[:-4] + ("AAAA" if signature[-4:] != "AAAA" else "BBBB")])
        for name, token in rejected.items():
            with self.subTest(name=name):
                self.assertIsNone(await verifier.verify_token(token))
        self.assertIsNotNone(await verifier.verify_token(good))

    async def test_unknown_key_id_refetches_at_most_once_a_minute(self):
        keys = FakeKeyServer()
        now = [time.time()]
        verifier = keys.verifier(clock=lambda: now[0])
        self.assertIsNotNone(await verifier.verify_token(signed(okta_claims())))
        self.assertEqual(keys.calls, 2)
        rotated = signed(okta_claims(), key=OTHER_KEY, kid="fixture-rotated")
        self.assertIsNone(await verifier.verify_token(rotated))
        self.assertEqual(keys.calls, 2)  # fetched less than a minute ago: no refetch yet
        now[0] += remote.KEY_REFRESH_SECONDS
        self.assertIsNone(await verifier.verify_token(rotated))
        self.assertIsNone(await verifier.verify_token(signed(okta_claims(), key=OTHER_KEY, kid="fixture-junk")))
        self.assertEqual(keys.calls, 3)  # one refetch, not one per token
        keys.keys.append(public_jwk(OTHER_KEY, "fixture-rotated", alg="RS256"))
        now[0] += remote.KEY_REFRESH_SECONDS
        self.assertIsNotNone(await verifier.verify_token(rotated))
        self.assertEqual(keys.calls, 4)

    async def test_declared_key_algorithm_is_enforced(self):
        keys = FakeKeyServer()
        verifier = keys.verifier()
        self.assertIsNone(await verifier.verify_token(signed(okta_claims(), algorithm="PS256")))
        keys.keys = [public_jwk(SIGNING_KEY, "fixture-key")]  # no alg: any listed asymmetric one fits the key
        self.assertIsNotNone(await keys.verifier().verify_token(signed(okta_claims(), algorithm="PS256")))

    async def test_key_fetch_failure_is_an_outage(self):
        keys = FakeKeyServer()
        keys.down = True
        verifier = keys.verifier()
        with self.assertRaises(remote.AuthorizationUnavailable):
            await verifier.verify_token(signed(okta_claims()))
        calls = keys.calls
        with self.assertRaises(remote.AuthorizationUnavailable):
            await verifier.verify_token(signed(okta_claims()))
        self.assertEqual(keys.calls, calls)  # no second fetch within the minute
        self.assertIs(remote.IntrospectionUnavailable, remote.AuthorizationUnavailable)

    async def test_requests_during_a_key_fetch_wait_for_its_outcome(self):
        keys = FakeKeyServer()
        slow = keys.handle

        async def handle(request):
            await asyncio.sleep(0.05)
            return slow(request)

        verifier = remote.JWTVerifier(issuer=ISSUER, resource_url=RESOURCE, owner_subject=OWNER, allowed_clients=[CLIENT],
                                      http=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
        results = await asyncio.gather(*[verifier.verify_token(signed(okta_claims())) for _ in range(3)])
        self.assertTrue(all(result is not None for result in results), results)
        self.assertEqual(keys.calls, 2)  # one discovery and one key fetch for all three
        keys.down = True
        outage = remote.JWTVerifier(issuer=ISSUER, resource_url=RESOURCE, owner_subject=OWNER, allowed_clients=[CLIENT],
                                    http=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
        results = await asyncio.gather(*[outage.verify_token(signed(okta_claims())) for _ in range(3)],
                                       return_exceptions=True)
        self.assertTrue(all(isinstance(result, remote.AuthorizationUnavailable) for result in results), results)

    async def test_a_failed_refetch_is_an_outage_for_unknown_keys_all_minute(self):
        keys = FakeKeyServer()
        now = [time.time()]
        verifier = keys.verifier(clock=lambda: now[0])
        good = signed(okta_claims())
        self.assertIsNotNone(await verifier.verify_token(good))
        now[0] += remote.KEY_REFRESH_SECONDS
        keys.down = True
        rotated = signed(okta_claims(), key=OTHER_KEY, kid="fixture-rotated")
        for _ in range(2):
            with self.assertRaises(remote.AuthorizationUnavailable):
                await verifier.verify_token(rotated)
        self.assertIsNotNone(await verifier.verify_token(good))  # a known key still works

    async def test_an_empty_key_set_answer_keeps_the_working_keys(self):
        keys = FakeKeyServer()
        now = [time.time()]
        verifier = keys.verifier(clock=lambda: now[0])
        good = signed(okta_claims())
        self.assertIsNotNone(await verifier.verify_token(good))
        now[0] += remote.KEY_REFRESH_SECONDS
        working, keys.keys = keys.keys, []
        with self.assertRaises(remote.AuthorizationUnavailable):
            await verifier.verify_token(signed(okta_claims(), key=OTHER_KEY, kid="fixture-junk"))
        keys.keys = working
        self.assertIsNotNone(await verifier.verify_token(good))

    async def test_explicit_jwks_url_skips_discovery(self):
        keys = FakeKeyServer()
        verifier = keys.verifier(jwks_url=KEYS_URL)
        self.assertIsNotNone(await verifier.verify_token(signed(okta_claims())))
        self.assertEqual(keys.calls, 1)


class SignatureModeTests(GatewayCase):
    def use_signatures(self, **limits):
        self.keys = FakeKeyServer()
        self.app = remote.build_app(self.root, resource_url=RESOURCE, issuer=ISSUER, verifier=self.keys.verifier(),
                                    servers=self.servers, **limits)

    async def test_scopes_pick_the_profile(self):
        self.use_signatures()
        async with self.serving():
            write = await self.tools(signed(okta_claims()))
            read = await self.tools(signed(okta_claims(scp="gizmo.read")))
            denied = await self.rpc("tools/list", token=signed(okta_claims(scp=["profile"])))
            missing = await self.rpc("tools/list", token=signed(okta_claims(sub="fixture-someone-else")))
        self.assertIn("capture_input", write)
        self.assertNotIn("capture_input", read)
        self.assertIn("discover", read)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(missing.status_code, 401)
        self.assertIn(METADATA, missing.headers["www-authenticate"])

    async def test_a_flood_of_made_up_tokens_never_calls_out_or_locks_out_the_owner(self):
        self.use_signatures(introspections=remote.RateLimiter(limit=3))
        async with self.serving():
            self.assertEqual((await self.rpc("ping", token=signed(okta_claims()))).status_code, 200)
            calls = self.keys.calls
            statuses = {(await self.rpc("ping", token=f"fixture-bogus-{n}")).status_code for n in range(40)}
            statuses |= {(await self.rpc("ping", token=signed(okta_claims(sub=f"fixture-{n}")))).status_code
                         for n in range(10)}
            self.assertEqual(statuses, {401})
            self.assertEqual(self.keys.calls, calls)
            fresh = signed(okta_claims(jti="fixture-fresh"))  # a first use, as after a refresh
            self.assertEqual((await self.rpc("ping", token=fresh)).status_code, 200)

    async def test_key_outage_gives_503(self):
        self.use_signatures()
        self.keys.down = True
        async with self.serving():
            response = await self.rpc("ping", token=signed(okta_claims()))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["retry-after"], str(remote.RETRY_SECONDS))


class ModeSelectionTests(unittest.TestCase):
    def args(self, **changes):
        values = dict(issuer=ISSUER, resource_url=RESOURCE, owner_subject=OWNER, allowed_client=[CLIENT],
                      jwks_url=None, introspection_url=None, introspection_credentials=None)
        return argparse.Namespace(**{**values, **changes})

    def test_signature_mode_is_the_default_and_takes_no_secret(self):
        self.assertIsInstance(remote.build_verifier(self.args()), remote.JWTVerifier)
        self.assertEqual(remote.build_verifier(self.args(jwks_url=KEYS_URL)).jwks_url, KEYS_URL)
        for changes in ({"introspection_credentials": Path("/nonexistent/introspection.json")},
                        {"introspection_url": INTROSPECT, "jwks_url": KEYS_URL},
                        {"introspection_url": INTROSPECT},
                        {"jwks_url": "http://auth.example/keys"}):
            with self.subTest(changes=changes):
                self.assertRaises(ValueError, remote.build_verifier, self.args(**changes))


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.root, _ = core_fixture(self)
        self.credentials = self.root.parent / "introspection.json"
        self.credentials.write_text(json.dumps({"client_id": CLIENT, "client_secret": SECRET}))
        os.chmod(self.credentials, 0o600)

    def run_cli(self, *extra):
        command = [sys.executable, "-c", "from gizmo_core import gateway; gateway()", "--workspace", str(self.root),
                   "serve-http", "--resource-url", RESOURCE, "--issuer", ISSUER, "--introspection-url", INTROSPECT,
                   "--introspection-credentials", str(self.credentials), "--owner-subject", OWNER,
                   "--allowed-client", CLIENT, *extra]
        return subprocess.run(command, capture_output=True, text=True, timeout=60)

    def test_refuses_non_loopback_bind(self):
        for host in ("0.0.0.0", "192.0.2.10", "::", "gizmo.example"):
            with self.subTest(host=host):
                self.assertRaises(ValueError, remote.require_loopback, host)
        for host in ("127.0.0.1", "::1", "localhost"):
            remote.require_loopback(host)
        result = self.run_cli("--host", "0.0.0.0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("loopback", result.stderr)

    def test_refuses_credentials_open_to_others(self):
        self.assertEqual(remote.load_credentials(self.credentials), (CLIENT, SECRET))
        for mode in (0o644, 0o640, 0o602):
            os.chmod(self.credentials, mode)
            with self.subTest(mode=oct(mode)):
                self.assertRaises(PermissionError, remote.load_credentials, self.credentials)
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("chmod 600", result.stderr)
        self.assertNotIn(SECRET, result.stderr)

    def test_missing_credentials_file_is_one_line_error(self):
        self.credentials.unlink()
        self.assertRaises(ValueError, remote.load_credentials, self.credentials)
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("--introspection-credentials", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_refuses_credentials_without_introspection(self):
        command = [sys.executable, "-c", "from gizmo_core import gateway; gateway()", "--workspace", str(self.root),
                   "serve-http", "--resource-url", RESOURCE, "--issuer", ISSUER,
                   "--introspection-credentials", str(self.credentials), "--owner-subject", OWNER,
                   "--allowed-client", CLIENT]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 1)
        self.assertIn("only goes with --introspection-url", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_refuses_profile_flags(self):
        command = [sys.executable, "-c", "from gizmo_core import gateway; gateway()", "--workspace", str(self.root),
                   "--write", "serve-http", "--resource-url", RESOURCE, "--issuer", ISSUER,
                   "--introspection-url", INTROSPECT, "--introspection-credentials", str(self.credentials),
                   "--owner-subject", OWNER, "--allowed-client", CLIENT]
        self.assertEqual(subprocess.run(command, capture_output=True, timeout=60).returncode, 2)


if __name__ == "__main__":
    unittest.main()
