"""Evolution capabilities retain read/write/reviewer/worker separation at MCP boundaries."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import gateway


class EvolutionGatewayTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / '.gizmo-workspace').touch()
        for args in (['init', '-q'], ['add', '.'], ['-c', 'user.name=Fixture',
                     '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'seed']):
            subprocess.run(['git', '-C', str(self.root), *args], capture_output=True, check=True)

    def names(self, **profile):
        server = gateway.build_server(self.root, profile.pop('writable', False),
                                      profile.pop('can_execute', False), **profile)
        return {tool.name for tool in asyncio.run(server.list_tools())}

    def test_profiles_do_not_give_workers_promotion_authority(self):
        read = self.names()
        self.assertIn('discover_evolution', read)
        self.assertIn('query_domain', read)
        self.assertNotIn('capture_claim', read)
        write = self.names(writable=True)
        self.assertIn('capture_claim', write)
        self.assertNotIn('review_domain_change', write)
        review = self.names(writable=True, can_execute=True)
        self.assertIn('review_domain_change', review)
        self.assertIn('rollback_domain', review)
        worker = self.names(evolution_worker_id='fixture-worker')
        self.assertIn('claim_evolution_work', worker)
        self.assertIn('submit_evolution_result', worker)
        self.assertNotIn('bootstrap_domain', worker)
        self.assertNotIn('review_domain_change', worker)
        self.assertNotIn('capture_input', worker)
        with self.assertRaises(ValueError):
            self.names(evolution_worker_id='fixture-worker', writable=True)

    def test_write_profiles_correct_claims_and_unattended_cannot_record_the_users_approval(self):
        from core import Core
        from test_evolution import owner_word
        self.assertLessEqual({'update_claim', 'correct_claim'}, self.names(writable=True))
        self.assertIn('correct_claim', self.names(writable=True, unattended=True))
        with self.assertRaises(ValueError):
            self.names(unattended=True)
        core = Core(self.root, writable=True)
        saved = core.capture_input(operation_id='fixture-source', title='Fictional source', input_type='observation',
            content='The fictional reading room opens at nine.', author='Fixture source', captured='2026-12-03',
            coverage='full', tags=['fixture'], expected_revision=core.discover()['revision'])
        source = {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}
        approval = owner_word(core)

        def call(server, name, arguments):
            async def run():
                return await server.call_tool(name, arguments)
            return asyncio.run(run())
        attended, unattended = (gateway.build_server(self.root, True, False, unattended=flag) for flag in (False, True))
        revision = call(attended, 'discover_evolution', {'include_details': False})[1]['revision']
        claim = call(attended, 'capture_claim', {'operation_id': 'fixture-claim', 'domain': 'library',
            'subject': 'Reading room', 'predicate': 'opens_at', 'value': '09:00', 'sources': [source],
            'expected_revision': revision})[1]['result']['claim_id']
        fix = {'claim_id': claim, 'value': '10:00', 'reason': 'Fictional owner says ten',
               'approved_by': approval['approved_by'], 'approval_sources': approval['approval_sources']}
        revision = call(attended, 'discover_evolution', {'include_details': False})[1]['revision']
        with self.assertRaisesRegex(Exception, 'user present'):
            call(unattended, 'correct_claim', {**fix, 'operation_id': 'fixture-fix-1', 'expected_revision': revision})
        fixed = call(attended, 'correct_claim', {**fix, 'operation_id': 'fixture-fix-2', 'expected_revision': revision})
        self.assertEqual(fixed[1]['result']['approval'], 'explicit')

    def test_history_is_a_read_and_only_attended_saves_relabel_or_retire(self):
        tools = {'relabel_claims', 'retire_claims', 'undo_claim_change'}
        self.assertIn('get_claim_history', self.names())
        self.assertLessEqual(tools, self.names(writable=True))
        self.assertFalse(tools & self.names())
        self.assertFalse(tools & self.names(evolution_worker_id='fixture-worker'))
        server = gateway.build_server(self.root, True, False, unattended=True)
        words = {'approved_by': 'ent-' + '0' * 16, 'approval_sources': [
            {'source_id': 'fixture', 'revision': 'fixture', 'locator': 'line 1'}]}
        for name, arguments in (('relabel_claims', {'claims': [{'claim_id': 'x'}], **words}),
                                ('retire_claims', {'claims': [{'claim_id': 'x'}]}), ('undo_claim_change', {'change_id': 'x'})):
            with self.subTest(name), self.assertRaisesRegex(Exception, 'user present'):
                asyncio.run(server.call_tool(name, {'operation_id': 'fixture', 'reason': 'Fictional', 'expected_revision': 'x', **arguments}))

    def test_unattended_and_worker_servers_cannot_make_rules_but_unattended_applies_one(self):
        from core import Core
        from test_evolution import owner_word
        tools = {'create_standing_rule', 'remove_standing_rule', 'answer_claim_proposal'}
        self.assertLessEqual(tools, self.names(writable=True))
        self.assertFalse(tools & self.names())
        self.assertFalse(tools & self.names(evolution_worker_id='fixture-worker'))
        core = Core(self.root, writable=True); approval = owner_word(core)
        def note(operation, words, author):
            saved = core.capture_input(operation_id=operation, title='Fictional note', input_type='observation', content=words,
                author=author, captured='2026-12-03', coverage='full', tags=['fixture'], expected_revision=core.discover()['revision'])
            return {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}
        first, moved = note('fixture-a', 'Requested.', 'Library desk'), note('fixture-b', 'Ready.', 'Library desk')
        def call(server, name, **arguments):
            async def run():
                revision = (await server.call_tool('discover_evolution', {'include_details': False}))[1]['revision']
                return (await server.call_tool(name, {**arguments, 'expected_revision': revision}))[1]['result']
            return asyncio.run(run())
        attended, unattended = (gateway.build_server(self.root, True, True, can_review=False, unattended=flag) for flag in (False, True))
        claim = call(attended, 'capture_claim', operation_id='fixture-claim', domain='library', subject='Tidal Atlas',
                     predicate='stage', value='requested', sources=[first])['claim_id']
        rule = {'domain': 'library', 'predicates': ['stage'], 'trigger': 'The library says it moved on', 'evidence': [
            {'name': 'notice', 'description': "The library's notice", 'input_types': ['observation'], 'author': 'Library desk',
             'min_trust': 'untrusted'}], **approval}
        with self.assertRaisesRegex(Exception, 'user present'):
            call(unattended, 'create_standing_rule', operation_id='fixture-rule-1', **rule)
        made = call(attended, 'create_standing_rule', operation_id='fixture-rule-2', **rule)['rule_id']
        with self.assertRaisesRegex(Exception, 'user present'):
            call(unattended, 'remove_standing_rule', operation_id='fixture-end', rule_id=made, reason='Tidy up', **approval)
        with self.assertRaisesRegex(Exception, 'user present'):
            call(unattended, 'execute_operation', operation_id='fixture-run', proposal_id='any', confirmed=True,
                 approved_by=approval['approved_by'], approval_sources=[approval['approval_sources'][0]['source_id']])
        changed = call(unattended, 'update_claim', operation_id='fixture-move', claim_id=claim, value='ready', reason='The notice says so',
                       sources=[moved], approval='standing', standing_rule={'rule_id': made, 'evidence': {'notice': moved}})
        self.assertEqual(changed['approval'], 'standing')

    def test_contract_additions_are_added_on_write_and_unattended_and_reviewed_only_attended(self):
        from core import Core
        from test_evolution import owner_word
        tools = {'add_to_contract', 'review_contract_additions'}
        self.assertLessEqual(tools, self.names(writable=True))
        self.assertLessEqual(tools, self.names(writable=True, unattended=True))
        self.assertFalse(tools & self.names())
        self.assertFalse(tools & self.names(evolution_worker_id='fixture-worker'))
        core = Core(self.root, writable=True)
        saved = core.capture_input(operation_id='fixture-source', title='Fictional source', input_type='observation',
            content='Tidal Atlas is requested.', author='Fixture source', captured='2026-12-03', coverage='full',
            tags=['fixture'], expected_revision=core.discover()['revision'])
        source = {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}
        approval = owner_word(core)
        def call(server, name, **arguments):
            async def run():
                revision = (await server.call_tool('discover_evolution', {'include_details': False}))[1]['revision']
                return (await server.call_tool(name, {**arguments, 'expected_revision': revision}))[1]['result']
            return asyncio.run(run())
        operator = gateway.build_server(self.root, True, True)
        agent = gateway.build_server(self.root, True, False)
        unattended = gateway.build_server(self.root, True, False, unattended=True)
        call(operator, 'bootstrap_domain', operation_id='fixture-boot', domain='library', reason='Fictional contract',
             contract={'predicates': {'loan': {'value_type': 'object', 'cardinality': 'one', 'temporal': False,
                                               'fields': {'stage': 'string'}, 'required': ['stage']}}})
        claim = call(agent, 'capture_claim', operation_id='fixture-claim', domain='library', subject='Tidal Atlas',
                     predicate='loan', value={'stage': 'requested'}, sources=[source])['claim_id']
        with self.assertRaisesRegex(Exception, 'add_to_contract'):
            call(agent, 'update_claim', operation_id='fixture-early', claim_id=claim, sources=[source],
                 reason='Fictional', changes={'shelf': 'B2'})
        added = call(unattended, 'add_to_contract', operation_id='fixture-add', domain='library', predicate='loan',
                     fields={'shelf': 'string'}, reason='Loans keep a shelf mark', sources=[source],
                     existing=['stage'])
        self.assertEqual(added['status'], 'provisional')
        updated = call(unattended, 'update_claim', operation_id='fixture-shelf', claim_id=claim, sources=[source],
                       reason='Fictional', changes={'shelf': 'B2'})
        self.assertEqual(updated['changed_fields'], ['shelf'])
        review = {'operation_id': 'fixture-review', 'reason': 'Fictional owner said yes', **approval,
                  'decisions': [{'addition_id': added['added'][0]['addition_id'], 'decision': 'confirm'}]}
        with self.assertRaisesRegex(Exception, 'user present'):
            call(unattended, 'review_contract_additions', **review)
        self.assertEqual(call(agent, 'review_contract_additions', **review)['versions'], {'library': 2})

    def test_stdio_discovery_and_cli_share_separate_revision(self):
        async def check():
            params = StdioServerParameters(command=sys.executable, args=[
                str(Path(gateway.__file__)), '--workspace', str(self.root), 'serve'])
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                result = await client.call_tool('discover_evolution', {})
                self.assertFalse(result.isError, result.content)
                cli = subprocess.run([sys.executable, str(Path(gateway.__file__)),
                    '--workspace', str(self.root), 'call', 'discover_evolution', '{}'],
                    capture_output=True, text=True)
                self.assertEqual(cli.returncode, 0, cli.stderr)
                self.assertEqual(json.loads(cli.stdout), result.structuredContent)
                denied = await client.call_tool('review_domain_change', {})
                self.assertTrue(denied.isError)
        asyncio.run(check())

    def test_capture_claim_tool_documents_calendar_dates_and_preserved_timestamps(self):
        server=gateway.build_server(self.root,True,False)
        tool=next(t for t in asyncio.run(server.list_tools()) if t.name=='capture_claim')
        self.assertIn('calendar-valid YYYY-MM-DD',tool.description)
        self.assertIn('never datetime timestamps',tool.description)
        self.assertIn('full source timestamps in value',tool.description)

    def test_stdio_query_compact_option_schema_and_full_default_parity(self):
        from core import Core
        from evolution import Evolution
        from test_evolution_context import reconstruct_query
        core=Core(self.root,writable=True)
        saved=core.capture_input(operation_id='compact-fixture-source',title='Fictional source',input_type='observation',
            content='Fixture Pump inspection is pending.',coverage='full',author='Fixture author',captured='2026-12-04',
            tags=['fixture'],expected_revision=core.discover()['revision'])
        engine=Evolution(self.root,writable=True)
        engine.capture_claim('compact-fixture-claim','equipment','Fixture Pump','inspection','pending',
            [{'source_id':saved['result']['source_id'],'revision':saved['revision'],'locator':'line 1'}],
            engine.discover_evolution()['revision'])
        before=engine.store.read()
        async def check():
            params=StdioServerParameters(command=sys.executable,args=[str(Path(gateway.__file__)),
                '--workspace',str(self.root),'serve'])
            async with stdio_client(params) as streams,ClientSession(*streams) as client:
                await client.initialize()
                tool=next(t for t in (await client.list_tools()).tools if t.name=='query_domain')
                option=tool.inputSchema['properties']['evidence_format']
                self.assertEqual(option['enum'],['full','compact_v1']);self.assertEqual(option['default'],'full')
                self.assertNotIn('evidence_format',tool.inputSchema.get('required',[]))
                full=await client.call_tool('query_domain',{'domain':'equipment'})
                explicit=await client.call_tool('query_domain',{'domain':'equipment','evidence_format':'full'})
                compact=await client.call_tool('query_domain',{'domain':'equipment','evidence_format':'compact_v1'})
                for result in (full,explicit,compact):self.assertFalse(result.isError,result.content)
                self.assertEqual(explicit.structuredContent,full.structuredContent)
                self.assertEqual(reconstruct_query(compact.structuredContent),full.structuredContent)
                self.assertNotIn('evidence_format',full.structuredContent)
                for invalid in ('compact_v2',None,True):
                    denied=await client.call_tool('query_domain',{'domain':'equipment','evidence_format':invalid})
                    self.assertTrue(denied.isError)
        asyncio.run(check())
        self.assertEqual(engine.store.read(),before)

    def test_evolution_diagnostics_do_not_retain_claim_or_error_content(self):
        class Log:
            active = True
            def __init__(self):
                self.lines = []
            def write(self, event):
                self.lines.append(event)
        log = Log()
        marker = 'fictional-source-body-must-not-enter-diagnostics'
        def handler(value):
            return {'value': value}
        call = gateway._instrument(handler, 'capture_claim', log, content_free=True)
        self.assertEqual(call(value=marker), {'value': marker})
        def fail(value):
            raise ValueError(value)
        with self.assertRaises(ValueError):
            gateway._instrument(fail, 'capture_claim', log, content_free=True)(value=marker)
        self.assertEqual([row['outcome'] for row in log.lines], ['ok', 'error'])
        self.assertNotIn(marker, json.dumps(log.lines))
        self.assertNotIn('arguments', json.dumps(log.lines))

    def test_ordinary_core_search_exposes_provisional_claim_with_explicit_status(self):
        from core import Core
        from evolution import Evolution
        core = Core(self.root, writable=True)
        source = core.capture_input(operation_id='fixture-source', title='Fictional record',
            input_type='observation', content='Fixture Pump has a pending inspection.',
            coverage='full', author='Fixture', captured='2026-12-03', tags=['fixture'],
            expected_revision=core.discover()['revision'])
        engine = Evolution(self.root, writable=True)
        saved = engine.capture_claim('fixture-claim', 'equipment', 'Fixture Pump', 'inspection', 'pending',
            [{'source_id':source['result']['source_id'], 'revision':source['revision'], 'locator':'lines 1-1'}],
            engine.discover_evolution()['revision'])
        read = Core(self.root).get_context('Fixture Pump inspection', domain='equipment')
        self.assertEqual(len(read['matches']), 1)
        self.assertEqual(read['matches'][0]['claim_id'], saved['result']['claim_id'])
        self.assertEqual(read['matches'][0]['domain_status'], 'provisional')
        self.assertIn('evolution_revision', read)
        partial = Core(self.root).get_context('Fixture Pump absentfield', domain='equipment')
        self.assertEqual(partial['status'], 'partial')
        self.assertIn('absentfield', partial['matches'][0]['missing_terms'])
        engine.capture_claim('another-claim', 'equipment', 'Another Pump', 'inspection', 'pending',
            [{'source_id': source['result']['source_id'], 'revision': source['revision'], 'locator': 'lines 1-1'}],
            engine.discover_evolution()['revision'])
        exact = Core(self.root).get_context(saved['result']['claim_id'])
        self.assertEqual([r['claim_id'] for r in exact['matches']], [saved['result']['claim_id']])
        unknown = Core(self.root).get_context('cl-' + 'f' * 64)
        self.assertEqual(unknown['status'], 'no_match')
        self.assertEqual(unknown['matches'], [])

    def test_search_retries_changed_snapshot_and_rejects_persistent_churn(self):
        from core import Core
        from store import Conflict
        class Engine:
            def discover_evolution(self, **kwargs):
                return {'revision': 'new', 'domains': ['equipment']}
            def query_domain(self, *args, **kwargs):
                return {'revision': 'new', 'matches': [{'claim_id': 'fixture', 'source_id': 'fixture',
                        'domain': 'equipment'}]}
        engine = Engine()
        core = Core(self.root)
        with patch.object(core, '_has_evolution', return_value=True), patch.object(core, '_evolution', return_value=engine):
            with patch.object(engine, 'discover_evolution', side_effect=[
                    {'revision': 'old', 'domains': ['equipment']},
                    {'revision': 'new', 'domains': ['equipment']}]):
                result = core.get_context('Pump', domain='equipment')
                self.assertEqual(result['evolution_revision'], 'new')
                self.assertEqual(len(result['matches']), 1)
            with patch.object(engine, 'query_domain', return_value={'revision': 'changed', 'matches': []}):
                with self.assertRaises(Conflict):
                    core.get_context('Pump', domain='equipment')


if __name__ == '__main__':
    unittest.main()
