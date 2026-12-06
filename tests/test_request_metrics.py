"""Telemetry is content-minimized, task-local, bounded, and never a tool effect."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
import gateway
import request_metrics as metrics


class MetricsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name); (self.root / '.gizmo-workspace').touch()
        for args in (('init','-q'), ('add','.'), ('-c','user.name=Fixture','-c','user.email=x@example.invalid','commit','-qm','seed')):
            subprocess.run(['git','-C',str(self.root),*args],check=True,capture_output=True)

    def test_actual_mcp_success_error_unknown_tool_and_no_content(self):
        async def run():
            params=StdioServerParameters(command=sys.executable,args=[str(Path(gateway.__file__)), '--workspace',str(self.root),'serve'])
            async with stdio_client(params) as streams,ClientSession(*streams) as client:
                await client.initialize()
                results=await asyncio.gather(client.call_tool('get_context',{'query':'secret-marker-fictional'}),
                    client.call_tool('query_domain',{'domain':'bad domain'}),client.call_tool('secret-marker-fictional',{}))
                self.assertFalse(results[0].isError);self.assertTrue(results[1].isError);self.assertTrue(results[2].isError)
                for _ in range(100):
                    path=self.root/'.git/gizmo-core/metrics.jsonl'
                    if path.exists() and len(path.read_text().splitlines())==3:break
                    await asyncio.sleep(.01)
            rows=[json.loads(x) for x in path.read_text().splitlines()]
            self.assertEqual(len({r['request_id'] for r in rows}),3)
            self.assertTrue(any(r['inclusive_ms'].get('schema_metadata', 0) > 0 for r in rows))
            self.assertEqual(sorted(r['outcome'] for r in rows),['error','error','ok'])
            self.assertNotIn('secret-marker-fictional',json.dumps(rows))
            good=next(r for r in rows if r['outcome']=='ok')
            self.assertGreater(good['counts']['git_calls'],0)
            self.assertGreater(good['tool_result_bytes'],good['structured_bytes'])
            self.assertIsNone(good['queue_ms']);self.assertIsNone(good['wire_bytes'])
            import calllog
            report=calllog.stats(calllog.read_lines(self.root))
            self.assertEqual(report['calls'],3)
        asyncio.run(run())

    def test_task_contexts_and_terminal_cancel_timeout(self):
        async def run():
            server=gateway.build_server(self.root,False,False)
            # Replace SDK handler to exercise terminal boundaries without blocking synchronous work.
            async def terminal(req):
                metrics.count('own',int(req.params.arguments['count']))
                await asyncio.sleep(.001)
                if req.params.arguments['kind']=='cancel':raise asyncio.CancelledError()
                raise TimeoutError()
            server._mcp_server.request_handlers[types.CallToolRequest]=terminal
            metrics.install(server,self.root,'fixture','read')
            handler=server._mcp_server.request_handlers[types.CallToolRequest]
            results=await asyncio.gather(*(handler(types.CallToolRequest(method='tools/call',params=types.CallToolRequestParams(
                name='get_context',arguments={'kind':kind,'count':n}))) for n,kind in ((1,'cancel'),(7,'timeout'))),return_exceptions=True)
            self.assertTrue(all(isinstance(r,BaseException) for r in results))
            server.request_metrics.queue.join()
            rows=[json.loads(x) for x in (self.root/'.git/gizmo-core/metrics.jsonl').read_text().splitlines()]
            self.assertEqual({r['outcome'] for r in rows},{'cancelled','timeout'})
            self.assertEqual(sorted(r['counts']['own'] for r in rows),[1,7])
            self.assertIsNone(metrics.CURRENT.get())
        asyncio.run(run())

    def test_rotation_and_failed_sink_do_not_fail_request(self):
        sink=metrics.Sink(self.root/'metrics',{})
        with patch.object(metrics,'MAX_FILE_BYTES',200):
            for i in range(20):sink.submit({'n':i,'padding':'x'*60})
            sink.queue.join()
        self.assertLessEqual(len(list(sink.folder.glob('*.jsonl'))),2)
        self.assertLessEqual(sum(p.stat().st_size for p in sink.folder.glob('*.jsonl')),400)
        with patch.object(sink,'_write',side_effect=OSError('fixture')):
            sink.submit({'n':1});sink.queue.join()
        self.assertGreater(sink.dropped,0)


class WireTerminalTests(unittest.TestCase):
    def test_real_stdio_cancellation_and_server_deadline(self):
        from datetime import timedelta
        import os
        with TemporaryDirectory() as folder:
            root=Path(folder);(root/'.gizmo-workspace').touch()
            for args in (('init','-q'),('add','.'),('-c','user.name=Fixture','-c','user.email=x@example.invalid','commit','-qm','seed')):
                subprocess.run(['git','-C',str(root),*args],check=True,capture_output=True)
            script=root/'fixture_server.py'
            script.write_text('''import asyncio, os, sys, anyio, gizmo_core
sys.path.insert(0,str(gizmo_core.RUNTIME))
import gateway, request_metrics
from mcp import types
os.environ['GIZMO_REQUEST_METRICS']='off'
server=gateway.build_server(sys.argv[1],False,False)
@server.tool()
async def delayed(kind: str) -> dict:
    await asyncio.sleep(10)
    return {'done':True}
original=server._mcp_server.request_handlers[types.CallToolRequest]
async def deadline(req):
    if req.params.arguments.get('kind')=='timeout':
        with anyio.fail_after(.05):
            return await original(req)
    return await original(req)
server._mcp_server.request_handlers[types.CallToolRequest]=deadline
os.environ['GIZMO_REQUEST_METRICS']='on'
request_metrics.install(server,sys.argv[1],'fixture','read')
server.run(transport='stdio')
''')
            async def run():
                params=StdioServerParameters(command=sys.executable,args=[str(script),str(root)],env={**os.environ,'GIZMO_CALL_LOG':'off'})
                async with stdio_client(params) as streams,ClientSession(*streams) as client:
                    await client.initialize()
                    cancelled_id = client._request_id
                    with self.assertRaises(Exception):
                        await client.call_tool('delayed',{'kind':'cancel'},read_timeout_seconds=timedelta(seconds=.05))
                    await client.send_notification(types.ClientNotification(types.CancelledNotification(
                        method='notifications/cancelled',
                        params=types.CancelledNotificationParams(requestId=cancelled_id, reason='fixture cancellation'))))
                    with self.assertRaises(Exception):
                        await client.call_tool('delayed',{'kind':'timeout'})
                    path=root/'.git/gizmo-core/metrics.jsonl'
                    for _ in range(100):
                        if path.exists() and len(path.read_text().splitlines())==2:break
                        await asyncio.sleep(.01)
                    rows=[json.loads(x) for x in path.read_text().splitlines()]
                    self.assertEqual({r['outcome'] for r in rows},{'cancelled','timeout'})
            asyncio.run(run())

if __name__=='__main__':unittest.main()
