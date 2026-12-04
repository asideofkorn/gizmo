"""Real stdio MCP boundary: restricted capabilities, diagnostics and handoff."""
import asyncio
from contextlib import AsyncExitStack
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from reference_context import initialize
import context_gateway


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_cli_input_never_echoes_source_text(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'ws'
            initialize(root)
            secret = 'RAW_SENTINEL_SECRET'
            run = subprocess.run([sys.executable, context_gateway.__file__, '--workspace', str(root),
                '--write', 'call', 'register_source', '{"payload":"' + secret + '", broken'],
                capture_output=True, text=True)
            self.assertNotEqual(run.returncode, 0)
            self.assertNotIn(secret, run.stderr)

    async def test_real_mcp_schema_capture_exclusion_and_persistence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'ws'
            initialize(root)
            log = Path(td) / 'stderr'
            async with AsyncExitStack() as stack:
                err = stack.enter_context(log.open('w'))
                streams = await stack.enter_async_context(stdio_client(StdioServerParameters(
                    command=sys.executable, args=[str(Path(context_gateway.__file__)), '--workspace', str(root),
                    '--write', '--worker-id', 'test', 'serve']), errlog=err))
                session = await stack.enter_async_context(ClientSession(*streams))
                await session.initialize()
                tools = (await session.list_tools()).tools
                names = {t.name for t in tools}
                self.assertIn('record_check', names)
                self.assertIn('save_finding', names)
                self.assertNotIn('capture_input', names)
                self.assertNotIn('capture_file', names)
                self.assertNotIn('enqueue_due', names)
                check = next(t for t in tools if t.name == 'record_check')
                self.assertNotIn('content', check.inputSchema['properties'])
                self.assertFalse(check.inputSchema.get('additionalProperties', True))
                r = (await session.call_tool('discover', {})).structuredContent
                result = await session.call_tool('register_source', dict(operation_id='a', expected_revision=r['revision'],
                    connector='support', external_id='TK-1', url='https://support.example.invalid/TK-1'))
                self.assertFalse(result.isError)
                self.assertTrue(result.structuredContent['result']['source_id'])
                rejected = await session.call_tool('register_source', dict(operation_id='extra',
                    expected_revision=result.structuredContent['revision'], connector='support',
                    external_id='TK-2', url='https://support.example.invalid/TK-2', content='RAW_EXTRA_MARKER'))
                self.assertTrue(rejected.isError)
            self.assertNotIn('TK-1', log.read_text())
            self.assertNotIn('support.example.invalid', log.read_text())
            self.assertNotIn('RAW_EXTRA_MARKER', log.read_text())
            # Fresh process can read the same workspace without reinitializing it.
            run = subprocess.run([sys.executable, str(Path(context_gateway.__file__)), '--workspace', str(root),
                                  'call', 'get_context', '{"query":"TK-1"}'], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(json.loads(run.stdout)['sources'][0]['external_id'], 'TK-1')

    async def test_real_mcp_refresh_readback_gate_and_details(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'ws'
            initialize(root)
            async with AsyncExitStack() as stack:
                err = stack.enter_context((Path(td) / 'stderr').open('w'))
                streams = await stack.enter_async_context(stdio_client(StdioServerParameters(
                    command=sys.executable, args=[str(Path(context_gateway.__file__)), '--workspace', str(root),
                    '--write', '--worker-id', 'reviewer', 'serve']), errlog=err))
                session = await stack.enter_async_context(ClientSession(*streams))
                await session.initialize()
                listed = (await session.list_tools()).tools
                save_schema = next(t.inputSchema for t in listed if t.name == 'save_finding')
                self.assertIn('facts', save_schema['properties'])
                self.assertIn('source_metadata', save_schema['properties'])
                definition = save_schema['$defs']['SourceMetadata']
                self.assertEqual(set(definition['required']), {'related_links', 'historical_dates', 'exact_identifiers'})
                self.assertFalse(definition['additionalProperties'])
                n = 0
                async def write(name, **args):
                    nonlocal n
                    n += 1
                    revision = (await session.call_tool('discover', {})).structuredContent['revision']
                    return await session.call_tool(name, dict(operation_id=f'op-{n}', expected_revision=revision, **args))
                source = (await write('register_source', connector='support', external_id='T-1',
                                     url='https://example.invalid/T-1')).structuredContent['result']['source_id']
                work = (await write('enqueue_refresh', connector='support', scope='demo', query='',
                                   window_start='2026-12-01T00:00:00Z', window_end='2026-12-02T00:00:00Z')).structuredContent['result']['work_id']
                attempt = (await write('claim_refresh', work_id=work)).structuredContent['result']['attempt']
                check = (await write('record_check', source_id=source, status='available', source_revision='2',
                                    work_id=work, attempt=attempt)).structuredContent['result']['check_id']
                missing = await write('finish_refresh', work_id=work, attempt=attempt, coverage='complete')
                self.assertTrue(missing.isError)
                saved = await write('save_finding', key='export', summary='Export proposal.',
                                    evidence=[dict(check_id=check, locator='line:2')],
                                    facts=[dict(text='Export limit is 25 MB.', evidence_index=0)],
                                    decision_details=[dict(category='unknown', text='No accepted date.', evidence_index=0)],
                                    source_metadata=dict(
                                        related_links=[dict(url='https://engineering.example.invalid/ENG-21', external_id='ENG-21', evidence_index=0)],
                                        historical_dates=[dict(role='reported_at', value='2026-01-02', evidence_index=0)],
                                        exact_identifiers=[dict(kind='event_name', value='parcel.transport.arrived', evidence_index=0)]))
                self.assertFalse(saved.isError)
                omitted = await write('save_finding', key='export', summary='Export proposal.',
                                      evidence=[dict(check_id=check, locator='line:2')],
                                      facts=[dict(text='Export limit is 25 MB.', evidence_index=0)],
                                      decision_details=[dict(category='unknown', text='No accepted date.', evidence_index=0)])
                self.assertTrue(omitted.isError)
                bad_metadata = await write('save_finding', key='another', summary='Invalid metadata.',
                    evidence=[dict(check_id=check, locator='line:2')], source_metadata=dict(
                        related_links=[], historical_dates=[], exact_identifiers=[dict(kind='event_name', value='parcel.arrived', evidence_index=1)]))
                self.assertTrue(bad_metadata.isError)
                review = (await session.call_tool('review_refresh', dict(work_id=work, attempt=attempt))).structuredContent
                self.assertEqual(review['items'][1]['finding']['decision_details'][0]['text'], 'No accepted date.')
                self.assertEqual(review['items'][1]['finding']['facts'],
                                 [dict(text='Export limit is 25 MB.', evidence_index=0)])
                self.assertEqual(review['items'][1]['finding']['source_metadata']['related_links'][0]['target_status'], 'not_fetched')
                fetched = (await session.call_tool('get_context', dict(query='parcel.transport.arrived'))).structuredContent
                self.assertEqual(fetched['findings'][0]['finding_id'], saved.structuredContent['result']['finding_id'])
                # The ordinary claim is searchable independently of the summary and
                # retains an explicit binding through a real transport round trip.
                fact_context = (await session.call_tool('get_context', dict(query='25 MB'))).structuredContent
                fact = fact_context['findings'][0]['facts'][0]
                self.assertEqual(fact_context['findings'][0]['evidence'][fact['evidence_index']]['locator'], 'line:2')
                finished = await write('finish_refresh', work_id=work, attempt=attempt, coverage='complete',
                                       review_tokens=[review['review_token']])
                self.assertFalse(finished.isError)
                self.assertEqual(finished.structuredContent['result']['retention_status'], 'reviewed')

    async def test_readonly_surface_and_error_log_are_content_free(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'ws'
            initialize(root)
            server = context_gateway.build_server(root)
            names = {t.name for t in await server.list_tools()}
            self.assertEqual(names, {'discover', 'get_context', 'list_refresh'})
            secret = 'SOURCE_BODY_MARKER_DO_NOT_RETAIN'
            run = subprocess.run([sys.executable, context_gateway.__file__, '--workspace', str(root), '--write',
                'call', 'register_source', json.dumps(dict(operation_id='x',expected_revision='0',connector='support',
                external_id='a',url='https://example.invalid/?token=' + secret))], capture_output=True, text=True)
            self.assertNotEqual(run.returncode, 0)
            self.assertNotIn(secret, run.stderr)
            self.assertNotIn(secret.encode(), (root / 'context.sqlite3').read_bytes())


if __name__ == '__main__':
    unittest.main()
