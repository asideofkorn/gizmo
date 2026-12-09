import asyncio
import subprocess
import sys
import tempfile
import unittest

import gizmo_core
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_store import workspace

HERE = Path(gizmo_core.RUNTIME)


class WorkGatewayTests(unittest.TestCase):
    def test_operator_seed_and_real_worker_tool_surface(self):
        async def check(root):
            command = [sys.executable, str(HERE / "work_runner.py"), "--workspace", str(root)]
            subprocess.run(command + ["seed-demo"], check=True, capture_output=True)
            params = StdioServerParameters(command=sys.executable, args=[
                str(HERE / "gateway.py"), "--workspace", str(root), "--worker-id", "agent-1", "serve"])
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                names = {t.name for t in (await client.list_tools()).tools}
                self.assertEqual(names, {"list_work","claim_work","get_work_context","checkpoint_work",
                                         "submit_result","report_blocker"})
                jobs = (await client.call_tool("list_work", {})).structuredContent
                self.assertEqual(len(jobs["eligible"]), 1)
            processed = subprocess.run(command + ["run-once", "--worker-id", "runner"], check=True,
                                       capture_output=True, text=True)
            self.assertIn("awaiting_review", processed.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace(root)
            asyncio.run(check(root))
