"""Fictional graph lifecycle regressions; no native model or private data calls."""
import asyncio
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import experiment
from test_evolution import legacy_correction
import graph_adapter
import source_adapter

HERE = Path(__file__).resolve().parent
RUNTIME = HERE.parents[1] / 'services/gizmo-core'
if not RUNTIME.is_dir():
    import gizmo_core
    RUNTIME = Path(gizmo_core.RUNTIME).resolve(strict=True)

# Fixture vocabulary only: the production runtime never imports this schema.
PEOPLE_SEED = {'predicates': {'employment': {
    'value_type': 'object', 'fields': {'organization': 'entity', 'role': 'string'},
    'required': ['organization', 'role'], 'cardinality': 'many', 'temporal': True}}}
STORAGE_SEED = {'predicates': {'stored_at': {
    'value_type': 'entity', 'cardinality': 'many', 'temporal': True}}}


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.body = ('Casey Example (casey.one@example.invalid) worked as an engineer at North Labs from 2025-01-01 through 2025-12-31.\n'
                     'The same Casey started as a designer at South Labs on 2026-01-01 and advises North Labs; the advisory start date is unknown.\n'
                     'Another Casey Example (casey.two@example.invalid) works at North Labs as a recruiter; dates are unknown.\n'
                     'Correction by Casey: the South Labs role is researcher, not designer.\n')
        self.entry = {'source_id': 'fictional-a', 'text': self.body,
                      'revision': hashlib.sha256(self.body.encode()).hexdigest(), 'source_author': 'Fictional author'}
        self.bundle = self.root / 'prefix.json'
        self.bundle.write_text(json.dumps({'schema_version': 1, 'entries': [self.entry]}))
        self.sha = source_adapter.sha256(self.bundle.read_bytes())
        self.archive = source_adapter.FrozenArchive(self.bundle, self.sha)
        self.paths = {}
        self.engines = []
        for arm in ('shared', 'candidate'):
            experiment.workspace(self.root / arm)
            self.engines.append(self.engine(arm, writable=True, can_execute=True))
        self.shared, self.candidate = self.engines

    def engine(self, arm='shared', **profile):
        return source_adapter.make_evolution(self.root / self.paths.get(arm, arm), runtime=RUNTIME, bundle=self.bundle,
                                             expected_sha256=self.sha, **profile)

    def bound(self, line=1):
        return {'source_id': 'fictional-a', 'revision': self.entry['revision'], 'locator': f'line {line}'}

    def context(self):
        return experiment.capture_context(self.archive, ['fictional-a'], self.shared, graph_mode=True)

    def result(self):
        return {'domains': [{'name': 'people', 'rationale': 'Evidence of employment relationships.', 'source_ids': ['fictional-a']}],
                'entities': [
                    {'local_id': 'casey_one', 'label': 'Casey Example', 'kind': 'person', 'keys': ['email:casey.one@example.invalid'], 'sources': [self.bound()]},
                    {'local_id': 'casey_two', 'label': 'Casey Example', 'kind': 'person', 'keys': ['email:casey.two@example.invalid'], 'sources': [self.bound(3)]},
                    {'local_id': 'north', 'label': 'North Labs', 'kind': 'organization', 'sources': [self.bound()]},
                    {'local_id': 'south', 'label': 'South Labs', 'kind': 'organization', 'sources': [self.bound(2)]}],
                'claims': [
                    {'domain': 'people', 'subject': '$entity:casey_one', 'predicate': 'employment',
                     'value': {'organization': '$entity:north', 'role': 'engineer'}, 'sources': [self.bound()],
                     'effective_from': '2025-01-01', 'effective_to': '2025-12-31'},
                    {'domain': 'people', 'subject': '$entity:casey_one', 'predicate': 'employment',
                     'value': {'organization': '$entity:south', 'role': 'designer'}, 'sources': [self.bound(2)], 'effective_from': '2026-01-01'},
                    {'domain': 'people', 'subject': '$entity:casey_one', 'predicate': 'employment',
                     'value': {'organization': '$entity:north', 'role': 'advisor'}, 'sources': [self.bound(2)]},
                    {'domain': 'people', 'subject': '$entity:casey_two', 'predicate': 'employment',
                     'value': {'organization': '$entity:north', 'role': 'recruiter'}, 'sources': [self.bound(3)]}]}

    def capture(self):
        return experiment.accept_capture(self.result(), self.context(), self.archive,
                                         self.shared, self.candidate, 'batch-1')

    def rows(self, engine=None, **query):
        view = (engine or self.shared).query_domain('people', **query)
        return view['matches'] + view['provisional']

    def test_same_graph_empty_people_seed_and_unrelated_seed(self):
        # Equal facts/answers in all three; a seed changes fit, not identity.
        for seed in (None, 'people', 'storage'):
            with self.subTest(seed=seed):
                if seed is not None:
                    self.tearDown_fixture_for_subtest(seed)
                    for engine in self.engines:
                        engine.bootstrap_domain('seed', seed, PEOPLE_SEED if seed == 'people' else STORAGE_SEED,
                                                'Reviewed fictional seed schema fixture', engine.discover_evolution()['revision'])
                report = self.capture()
                self.assertEqual(report['registered_entities'], 4)
                self.assertTrue(report['matched_entities']); self.assertTrue(report['matched_claims'])
                graph = graph_adapter.Graph(self.engine())
                candidates = graph.resolve_entity('Casey Example')['candidates']
                self.assertEqual(len(candidates), 2)
                self.assertEqual(graph.identity_questions()['total'], 1)
                casey = graph.resolve_entity('casey.one@example.invalid')['candidates'][0]['entity_id']
                roles = {r['value']['role'] for r in self.rows(subject=casey, at='2026-06-01')}
                self.assertEqual(roles, {'designer', 'advisor'})
                self.assertEqual({r['value']['role'] for r in self.rows(subject=casey, at='2025-06-01')}, {'engineer', 'advisor'})
                advisor = next(r for r in self.rows(subject=casey) if r['value']['role'] == 'advisor')
                self.assertIsNone(advisor['effective_from'])  # Unknown stays unknown, not confirmed historical employment.
                self.assertEqual(len(self.rows()), 4)
                self.assertEqual(len(self.shared.query_domain('people')['matches']), 4 if seed == 'people' else 0)
                self.assertEqual(experiment.claim_signature(self.shared), experiment.claim_signature(self.candidate))
                _, state = graph.core.store.read()
                self.assertNotIn(self.body, json.dumps(state))
                self.assertEqual(self.rows()[0]['original_authors'], ['Fictional author'])

    def tearDown_fixture_for_subtest(self, suffix):
        self.engines = []
        for arm in ('shared', 'candidate'):
            name = arm + '-' + suffix
            experiment.workspace(self.root / name)
            self.engines.append(self.engine(name, writable=True, can_execute=True))
        self.shared, self.candidate = self.engines
        self.paths = {arm: arm + '-' + suffix for arm in ('shared', 'candidate')}

    def test_bad_entity_references_and_sources_publish_nothing(self):
        for case in ('future', 'revision', 'outside', 'unknown', 'duplicate', 'bad_key', 'interval'):
            result = self.result()
            if case == 'future': result['entities'][0]['sources'][0]['source_id'] = 'future'
            if case == 'revision': result['entities'][0]['sources'][0]['revision'] = 'a' * 64
            if case == 'outside': result['entities'][0]['sources'][0]['locator'] = 'line 99'
            if case == 'unknown': result['claims'][0]['value']['organization'] = '$entity:missing'
            if case == 'duplicate': result['entities'][1]['local_id'] = 'casey_one'
            if case == 'bad_key': result['entities'][0]['keys'] = ['invalid']
            if case == 'interval': result['claims'][0]['effective_to'] = '2024-01-01'
            with self.subTest(case=case), self.assertRaises(ValueError):
                experiment.accept_capture(result, self.context(), self.archive, self.shared, self.candidate, 'batch')
            for engine in self.engines:
                self.assertEqual(graph_adapter.Graph(engine).snapshot(), [])
                self.assertEqual(self.rows(engine), [])

    def test_scope_rejects_unseen_lines_before_entity_write(self):
        ctx = experiment.capture_context(self.archive, ['fictional-a'], self.shared,
                                        unit={'source_id': 'fictional-a', 'start_line': 1, 'end_line': 1}, graph_mode=True)
        with self.assertRaisesRegex(ValueError, 'intervals'):
            experiment.accept_capture(self.result(), ctx, self.archive, self.shared, self.candidate, 'batch')
        self.assertEqual(graph_adapter.Graph(self.shared).snapshot(), [])

    def test_registration_retry_after_lost_ack_and_readonly_fence(self):
        graph = graph_adapter.Graph(self.shared, writable=True)
        args = dict(operation_id='retry', label='Casey Example', sources=[self.bound()], expected_revision=graph.discover_graph()['revision'])
        first = graph.capture_entity(**args)
        reopened = graph_adapter.Graph(self.engine(writable=True), writable=True)
        self.assertEqual(reopened.capture_entity(**args), first)
        self.assertEqual(len(reopened.snapshot()), 1)
        with self.assertRaises(PermissionError): graph_adapter.Graph(self.engine()).capture_entity(**args)
        self.bundle.write_text(self.bundle.read_text() + ' ')
        with self.assertRaises(ValueError): reopened.resolve_entity('Casey')

    def test_later_capture_reuses_handles_and_links_two_people_without_merging(self):
        self.capture()
        graph=graph_adapter.Graph(self.shared)
        one=graph.resolve_entity('casey.one@example.invalid')['candidates'][0]['entity_id']
        two=graph.resolve_entity('casey.two@example.invalid')['candidates'][0]['entity_id']
        result={'domains':[], 'entities':[], 'claims':[{
            'domain':'people','subject':one,'predicate':'shares_name_with','value':two,
            'sources':[self.bound(),self.bound(3)]}]}
        report=experiment.accept_capture(result,self.context(),self.archive,self.shared,self.candidate,'batch-2')
        self.assertEqual(report['registered_entities'],0)
        fresh=graph_adapter.Graph(self.engine())
        self.assertEqual(fresh.discover_graph()['entity_count'],4)
        edge=self.rows(predicate='shares_name_with')[0]
        self.assertEqual((edge['subject'],edge['value']),(one,two))
        self.assertEqual(len(fresh.resolve_entity('Casey Example')['candidates']),2)

    def test_unseeded_graph_can_gain_a_reviewed_contract_through_queue(self):
        import evolution_worker
        self.capture()
        self.assertEqual(self.candidate.query_domain('people')['matches'],[])
        before=experiment.claim_signature(self.candidate)
        worker=self.engine('candidate',writable=True,worker_id='fixture-worker')
        def handler(ctx,**_):
            if ctx['type']=='domain-draft':return {'contract':PEOPLE_SEED,'rationale':'Fictional extraction established recurring employment edges.'}
            return {'candidate_id':ctx['inputs']['candidate_id']}
        evolution_worker.run(worker,handler=handler,max_jobs=8,total_seconds=30)
        candidate=next(c['candidate_id'] for c in self.candidate.discover_evolution()['candidates'] if c['status']=='awaiting_review')
        self.candidate.review_domain_change('promote',candidate,True,'Scripted fixture review',self.candidate.discover_evolution()['revision'])
        self.assertEqual(len(self.candidate.query_domain('people')['matches']),4)
        self.assertEqual(experiment.claim_signature(self.candidate),before)
        self.assertEqual(graph_adapter.Graph(self.shared).snapshot(),graph_adapter.Graph(self.candidate).snapshot())

    def test_interrupted_mirror_is_detected_not_treated_as_parity(self):
        original = graph_adapter.Graph.capture_entity
        def fail_second(graph, *args, **kwargs):
            if graph.core.store.root == self.candidate.store.root: raise RuntimeError('simulated interruption')
            return original(graph, *args, **kwargs)
        ctx = self.context()
        with patch.object(graph_adapter.Graph, 'capture_entity', fail_second), self.assertRaises(RuntimeError): self.capture()
        self.assertEqual(len(graph_adapter.Graph(self.shared).snapshot()), 1)
        self.assertEqual(graph_adapter.Graph(self.candidate).snapshot(), [])
        with self.assertRaisesRegex(ValueError, 'entity state'):
            experiment.accept_capture(self.result(), ctx, self.archive, self.shared, self.candidate, 'batch-1')
        self.assertEqual(self.rows(), [])

    def test_protected_correction_survives_seed_evolution_and_rollback(self):
        import evolution_worker
        for engine in self.engines:
            engine.bootstrap_domain('seed', 'people', PEOPLE_SEED, 'Fictional seed', engine.discover_evolution()['revision'])
        self.capture()
        engine = self.candidate
        designer = next(r for r in self.rows(engine) if r['value']['role'] == 'designer')
        value = {**designer['value'], 'role': 'researcher'}
        # This harness reads sources from a frozen archive, not saved inputs, so it can't cite the user's words:
        # use a correction stored as before approval levels, which must keep its protection.
        legacy_correction(engine, 'user-correction', designer['claim_id'], value, 'Explicit fictional user correction')
        # Drive an actual leased schema change through deterministic injected output.
        engine.capture_claim('new-fact', 'people', designer['subject'], 'note', 'Fictional note', [self.bound(4)], engine.discover_evolution()['revision'])
        contract = copy.deepcopy(PEOPLE_SEED)
        contract['predicates']['note'] = {'value_type': 'string', 'cardinality': 'many', 'temporal': False}
        worker = self.engine('candidate', writable=True, worker_id='fixture-worker')
        def handler(ctx, **_):
            if ctx['type'] == 'domain-draft': return {'contract': contract, 'rationale': 'Retain relationship semantics and new note.'}
            return {'candidate_id': ctx['inputs']['candidate_id']}
        evolution_worker.run(worker, handler=handler, max_jobs=8, total_seconds=30)
        candidate = next(c['candidate_id'] for c in engine.discover_evolution()['candidates'] if c['status'] == 'awaiting_review')
        with self.assertRaises(PermissionError): worker.review_domain_change('deny', candidate, True, 'Not a reviewer', engine.discover_evolution()['revision'])
        before = experiment.claim_signature(engine)
        engine.review_domain_change('promote', candidate, True, 'Fictional semantic review', engine.discover_evolution()['revision'])
        engine.rollback_domain('rollback', 'people', 1, 'Fictional rollback', engine.discover_evolution()['revision'])
        self.assertEqual(experiment.claim_signature(engine), before)
        corrected = next(r for r in self.rows(engine) if r['claim_id'] == designer['claim_id'])
        self.assertEqual(corrected['value']['role'], 'researcher'); self.assertTrue(corrected['protected'])
        _, state = engine.store.read()
        self.assertEqual(state['claims'][designer['claim_id']]['versions'][0]['value']['role'], 'designer')

    def test_actual_mcp_writer_then_fresh_reader(self):
        async def connect(profile, action):
            params = StdioServerParameters(command=sys.executable, args=[str(HERE / 'source_adapter.py'),
                '--runtime', str(RUNTIME), '--workspace', str(self.root / 'shared'), '--bundle', str(self.bundle),
                '--expected-sha256', self.sha, '--profile', profile, '--graph-mode', '--with-sources'])
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                return await action(client)
        async def call(client, name, **args):
            result = await client.call_tool(name, args)
            self.assertFalse(result.isError, result.content)
            return result.structuredContent
        async def writer(client):
            tools = {t.name for t in (await client.list_tools()).tools}
            self.assertTrue({'capture_entity', 'resolve_entity', 'capture_claim'} <= tools)
            self.assertFalse({'confirm_identity', 'review_domain_change', 'correct_claim'} & tools)
            ids = []
            for n, label in enumerate(('Casey Example', 'North Labs')):
                revision = (await call(client, 'discover_graph'))['revision']
                saved = await call(client, 'capture_entity', operation_id=f'mcp-{n}', label=label,
                                   sources=[self.bound()], expected_revision=revision)
                ids.append(saved['result']['entity_id'])
            revision = (await call(client, 'discover_evolution'))['revision']
            await call(client, 'capture_claim', operation_id='mcp-edge', domain='people', subject=ids[0],
                       predicate='employer', value=ids[1], sources=[self.bound()], expected_revision=revision)
            return ids
        ids = asyncio.run(connect('writer', writer))
        async def reader(client):
            tools = {t.name for t in (await client.list_tools()).tools}
            self.assertNotIn('capture_entity', tools); self.assertNotIn('capture_claim', tools)
            found = await call(client, 'resolve_entity', query='Casey Example')
            self.assertEqual(found['candidates'][0]['entity_id'], ids[0])
            self.assertEqual(found['candidates'][0]['sources'],[self.bound()])
            self.assertEqual(found['candidates'][0]['evidence'][0]['author'],'Fictional author')
            result = await call(client, 'query_domain', domain='people', subject=ids[0])
            self.assertEqual(result['provisional'][0]['value'], ids[1])
            self.assertEqual(result['provisional'][0]['sources'], [self.bound()])
        asyncio.run(connect('reader', reader))


if __name__ == '__main__': unittest.main()
