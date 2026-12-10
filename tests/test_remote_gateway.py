"""serve-http: OAuth-protected Streamable HTTP for hosted connectors, against a fake authorization server."""

import contextlib
import functools
import json
import os
import subprocess
import sys
import time
import unittest

import httpx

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


class RemoteGatewayTests(unittest.IsolatedAsyncioTestCase):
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
        self.assertEqual((await self.rpc("tools/call", body=json.dumps(message).encode())).status_code, 413)
        statuses = [(await self.rpc("ping", token="fixture-read-token")).status_code for _ in range(remote.RATE_LIMIT + 1)]
        self.assertEqual(statuses[:remote.RATE_LIMIT], [200] * remote.RATE_LIMIT)
        self.assertEqual(statuses[-1], 429)
        self.assertEqual((await self.rpc("ping", token="fixture-write-token")).status_code, 200)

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

    async def test_introspection_failure_is_rejection(self):
        def down(request):
            raise httpx.ConnectError("unreachable", request=request)
        verifier = remote.IntrospectionVerifier(
            INTROSPECT, CLIENT, "wrong-secret", issuer=ISSUER, resource_url=RESOURCE, owner_subject=OWNER,
            allowed_clients=[CLIENT], http=httpx.AsyncClient(transport=httpx.MockTransport(down)))
        self.assertIsNone(await verifier.verify_token("fixture-read-token"))
        self.assertEqual(verifier.cache, {})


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

    def test_refuses_profile_flags(self):
        command = [sys.executable, "-c", "from gizmo_core import gateway; gateway()", "--workspace", str(self.root),
                   "--write", "serve-http", "--resource-url", RESOURCE, "--issuer", ISSUER,
                   "--introspection-url", INTROSPECT, "--introspection-credentials", str(self.credentials),
                   "--owner-subject", OWNER, "--allowed-client", CLIENT]
        self.assertEqual(subprocess.run(command, capture_output=True, timeout=60).returncode, 2)


if __name__ == "__main__":
    unittest.main()
