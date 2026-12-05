"""Original-byte delivery through the installed SDK's stdio and HTTP boundaries."""

import base64
import hashlib
import json
import unittest

import httpx
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.datastructures import Headers
from starlette.responses import Response

import gizmo_core
from test_image_capture import fixture_image, inline, sized_png
from test_tool_annotations import core_fixture, session


gateway = gizmo_core.load("gateway")
MAX_HTTP_BODY = 710_000


class ImageGatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root, self.stderr = core_fixture(self)
        self.raw = fixture_image()

    async def test_stdio_file_path_and_reader_scope_without_original_in_call_log(self):
        allowed = self.root.parent / "local-files"
        allowed.mkdir()
        path = allowed / "fixture.png"
        path.write_bytes(self.raw)
        async with session(self.root, ("--write", "--file-root", str(allowed)), stderr=self.stderr) as writer:
            read = await writer.call_tool("discover", {})
            result = await writer.call_tool("capture_image", {
                "operation_id": "fixture-stdio-image", "expected_revision": read.structuredContent["revision"],
                "mime_type": "image/png", "path": str(path), "captured": "2026-12-05",
            })
            self.assertFalse(result.isError, result.content)
            source = result.structuredContent["result"]["source_id"]
        async with session(self.root, stderr=self.stderr) as reader:
            response = await reader.call_tool("get_image_original", {"source_id": source})
            self.assertFalse(response.isError, response.content)
            self.assertEqual(base64.b64decode(response.structuredContent["data_base64"]), self.raw)
            self.assertNotIn("capture_image", {tool.name for tool in (await reader.list_tools()).tools})
        logs = self.root / ".git" / "gizmo-core"
        for recorded in logs.glob("calls-*.jsonl"):
            text = recorded.read_text()
            self.assertNotIn(str(path), text)
            self.assertNotIn(inline(self.raw), text)

    async def test_authenticated_http_mcp_fixture(self):
        # Test-only bearer scope selector over the installed SDK. Production
        # OAuth, reverse proxies and hosted app metadata have separate limits.
        readers = gateway.build_server(self.root, False, False, client_label="http-fixture")
        writers = gateway.build_server(self.root, True, False, client_label="http-fixture")
        read_manager, write_manager = (
            StreamableHTTPSessionManager(server._mcp_server, stateless=True, json_response=True,
                                         max_request_body_size=MAX_HTTP_BODY)
            for server in (readers, writers)
        )

        async def app(scope, receive, send):
            token = Headers(scope=scope).get("authorization")
            if token not in {"Bearer fixture-read", "Bearer fixture-write"}:
                await Response(status_code=401)(scope, receive, send)
                return
            manager = write_manager if token == "Bearer fixture-write" else read_manager
            await manager.handle_request(scope, receive, send)

        async with read_manager.run(), write_manager.run(), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture.example",
        ) as http:
            sequence = 0

            async def rpc(method, params, *, grant="fixture-write", truncate=False):
                nonlocal sequence
                sequence += 1
                message = {"jsonrpc": "2.0", "id": sequence, "method": method, "params": params}
                headers = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
                if grant is not None:
                    headers["authorization"] = f"Bearer {grant}"
                body = json.dumps(message).encode()
                return await http.post("/mcp", headers=headers, content=body[:-20] if truncate else body)

            discovery = await rpc("tools/call", {"name": "discover", "arguments": {}})
            self.assertEqual(discovery.status_code, 200)
            revision = discovery.json()["result"]["structuredContent"]["revision"]
            raw = sized_png(512 * 1024)
            arguments = {"operation_id": "fixture-http-image", "expected_revision": revision,
                         "mime_type": "image/png", "data_base64": inline(raw), "captured": "2026-12-05"}
            call = {"name": "capture_image", "arguments": arguments}
            denied = await rpc("tools/call", call, grant="fixture-read")
            self.assertTrue(denied.json()["result"]["isError"])
            self.assertEqual((await rpc("tools/call", call, grant=None)).status_code, 401)
            cut = await rpc("tools/call", call, truncate=True)
            self.assertEqual(cut.json()["error"]["code"], -32700)
            receipt_call = {"name": "get_capture_receipt", "arguments": {"operation_id": arguments["operation_id"],
                                                                       "requested_capture": "original_media"}}
            receipt = await rpc("tools/call", receipt_call, grant="fixture-read")
            self.assertEqual(receipt.json()["result"]["structuredContent"]["status"], "not_found")
            captured = await rpc("tools/call", call)
            self.assertEqual(captured.status_code, 200)
            self.assertFalse(captured.json()["result"].get("isError", False))
            receipt = await rpc("tools/call", receipt_call, grant="fixture-read")
            data = receipt.json()["result"]["structuredContent"]
            self.assertEqual(data["status"], "captured")
            source = data["receipt"]["result"]["source_id"]
            original = {"name": "get_image_original", "arguments": {"source_id": source}}
            self.assertEqual((await rpc("tools/call", original, grant=None)).status_code, 401)
            readback = await rpc("tools/call", original, grant="fixture-read")
            result = readback.json()["result"]["structuredContent"]
            self.assertEqual(result["original_image"]["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(base64.b64decode(result["data_base64"]), raw)

            over = {"name": "capture_image", "arguments": {**arguments, "data_base64": "A" * MAX_HTTP_BODY}}
            self.assertEqual((await rpc("tools/call", over)).status_code, 413)
