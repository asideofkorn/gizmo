"""Synthetic staged coordinator tests; all reasoning is an injected deterministic fake."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
spec=importlib.util.spec_from_file_location('knowledge_experiment_test_target',HERE/'experiment.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
RUNTIME=HERE.parents[1]/'services/gizmo-core'
if not RUNTIME.is_dir():
    import gizmo_core
    RUNTIME=Path(gizmo_core.RUNTIME).resolve(strict=True)


class FakeJournal:
    contexts=[]
    def __init__(self,run,state,client):self.state=state
    def remaining(self):return 900
    def elapsed(self):return 0
    def __call__(self,context,*,timeout):
        self.contexts.append(copy.deepcopy(context))
        kind=context['type']
        if kind=='concept-capture':
            source=context['inputs']['new_sources'][0]
            return {'domains':[{'name':'support','rationale':'A reported workflow problem needs durable references.',
                                'source_ids':[source['source_id']]}],
                    'claims':[{'domain':'support','subject':'Fictional account','predicate':'reported_issue',
                               'value':'delayed event','sources':[dict(source['binding'],locator='line 1')]}]}
        if kind=='wiki-maintenance':return {'markdown':'A fictional account reported a delayed event; source sample-a line 1. No fix is verified.'}
        if kind=='domain-draft':
            return {'contract':{'predicates':{'reported_issue':{'value_type':'string','cardinality':'many','temporal':False}}},
                    'rationale':'Preserve source-bound report observations without claiming a verified fix.'}
        if kind=='domain-evaluate':return {'candidate_id':context['inputs']['candidate_id']}
        raise AssertionError('Unexpected reasoning assignment')


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.prepared=self.root/'prepared';self.prepared.mkdir()
        body='A fictional account reported a delayed event.\nNo confirmed fix is recorded.\n'
        self.entry={'source_id':'sample-a','revision':hashlib.sha256(body.encode()).hexdigest(),
                    'text':body,'url':'https://support.example.invalid/issue/1',
                    'archive_sha256':'a'*64,'archive_date':'2026-03-31','title':'Fictional report','truncated':True}
        path=self.prepared/'prefix.json';path.write_text(json.dumps({'schema_version':1,'entries':[self.entry]}))
        self.batch={'batch_id':'batch-1','bundle':'prefix.json','sha256':module.prepare.sha(path),
                    'new_source_ids':['sample-a'],'visible_count':1,'evaluate':True}
        self.manifest={'runtime_path':str(RUNTIME),'batches':[self.batch],'plan':{'budget':dict(module.prepare.DEFAULT_BUDGET)}}
        module.write(self.prepared/'manifest.json',self.manifest)
        self.patched=patch.object(module.prepare,'verify',side_effect=lambda _:copy.deepcopy(self.manifest))
        self.patched.start();self.addCleanup(self.patched.stop)
        self.run=self.root/'run'
        with patch.object(module.client_identity,'pin',return_value={'client_binary':'/synthetic/client','client_version':'synthetic','client_sha256':'a'*64}):
            module.start(self.prepared,self.run,'codex')
        FakeJournal.contexts=[]

    def set_source_count(self,count):
        entries=[]
        for index in range(count):
            source_id=f'sample-{chr(97+index)}';body=f'Fictional report {index}.\nContext for record {index}.'
            entries.append({**self.entry,'source_id':source_id,'text':body,'revision':hashlib.sha256(body.encode()).hexdigest()})
        path=self.prepared/'prefix.json';module.write(path,{'schema_version':1,'entries':entries})
        self.manifest['batches'][0].update(sha256=module.prepare.sha(path),new_source_ids=[e['source_id'] for e in entries],visible_count=count)
        return entries

    def test_capture_unit_order_coverage_and_exact_total_budget(self):
        entries={f'source-{i}':{'text':'\n'.join('x'*1500 for _ in range(5))} for i in range(3)}
        units=module.capture_units(list(entries),entries)
        actual=[(u['source_id'],line) for u in units for line in range(u['start_line'],u['end_line']+1)]
        self.assertEqual(actual,[(sid,line) for sid in entries for line in range(1,6)])
        self.assertTrue(all(u['characters']<=5000 for u in units))
        remaining=32;budgets=[]
        for index,unit in enumerate(units):
            budget=(remaining+len(units)-index-1)//(len(units)-index)
            self.assertGreaterEqual(budget,1);budgets.append(budget);remaining-=budget
        self.assertEqual(sum(budgets),32)
        with self.assertRaises(ValueError):module.capture_units(['same','same'],{})

    def test_same_source_window_bindings_are_fenced_even_with_known_claims(self):
        body='First fictional fact.\n'+'x'*4990+'\nLater fictional fact.'
        entry={**self.entry,'text':body,'revision':hashlib.sha256(body.encode()).hexdigest()}
        path=self.prepared/'prefix.json';module.write(path,{'schema_version':1,'entries':[entry]})
        self.manifest['batches'][0]['sha256']=module.prepare.sha(path)
        run,state,m=module.checked(self.run);batch=m['batches'][0]
        shared=module.engine(run/'shared',m,batch,writable=True);candidate=module.engine(run/'candidate',m,batch,writable=True)
        archive=module.source_adapter.FrozenArchive(batch['_bundle'],batch['sha256'])
        units=module.capture_units(['sample-a'],archive.entries)
        for index,unit in enumerate(units):
            ctx=module.capture_context(archive,['sample-a'],shared,1,unit=unit)
            result=FakeJournal(run,state,'codex')(ctx,timeout=1)
            result['claims'][0]['subject']=f'fixture-{index}'
            result['claims'][0]['sources'][0]['locator']=f"line {unit['start_line']}"
            before=[x.discover_evolution()['revision'] for x in (shared,candidate)]
            bad=copy.deepcopy(result);bad['claims'][0]['sources'][0]['locator']='line 3' if index==0 else 'line 1'
            with self.assertRaisesRegex(ValueError,'current-unit'):
                module.accept_capture(bad,ctx,archive,shared,candidate,'batch-1',f'unit-{index}')
            self.assertEqual(before,[x.discover_evolution()['revision'] for x in (shared,candidate)])
            module.accept_capture(result,ctx,archive,shared,candidate,'batch-1',f'unit-{index}')
        self.assertEqual(module.claim_signature(shared),module.claim_signature(candidate))
        _,stored=shared.store.read();self.assertEqual(len(stored['claims']),len(units))
        self.assertEqual(len([j for j in stored['jobs'].values() if j['type']=='claim-extract']),len(units))

    def test_registered_larger_window_drives_actual_capture_and_claim_budget(self):
        body='\n'.join('Fictional evidence '+('x'*2980) for _ in range(6))
        entry={**self.entry,'text':body,'revision':hashlib.sha256(body.encode()).hexdigest()}
        path=self.prepared/'prefix.json';module.write(path,{'schema_version':1,'entries':[entry]})
        self.manifest['plan']['capture_window_target_characters']=20000
        self.manifest['batches'][0].update(sha256=module.prepare.sha(path),capture_units=module.capture_units(['sample-a'],{'sample-a':entry},20000))
        self.assertEqual(self.advance()['phase'],'awaiting_review')
        contexts=[c for c in FakeJournal.contexts if c['type']=='concept-capture']
        self.assertEqual(len(contexts),1);self.assertEqual(contexts[0]['spec']['output_schema']['properties']['claims']['maxItems'],32)
        self.assertEqual(contexts[0]['inputs']['new_sources'][0]['binding']['locator'],'lines 1-6')
        self.assertEqual(module.load(self.run/'batch-1/source-capture-report.json')['capture_units_planned'],1)

    def test_changed_frozen_window_plan_blocks_before_native_execution(self):
        self.manifest['batches'][0]['capture_units']=[]
        with patch.object(module,'Journal',FakeJournal),self.assertRaisesRegex(ValueError,'window plan changed'):
            module.advance(self.run,execute=True)
        self.assertEqual(FakeJournal.contexts,[])
        self.assertEqual(module.load(self.run/'state.json')['phase'],'blocked')

    def test_multi_source_units_preserve_claims_same_domain_and_unique_operations(self):
        entries=self.set_source_count(2)
        class GreedyJournal(FakeJournal):
            def __call__(self,context,*,timeout):
                result=super().__call__(context,timeout=timeout)
                if context['type']=='concept-capture':
                    budget=context['spec']['output_schema']['properties']['claims']['maxItems']
                    result['claims']=[{**copy.deepcopy(result['claims'][0]),'subject':f"{context['inputs']['new_sources'][0]['source_id']}-{i}",'value':f'event-{i} '+('x'*1000)} for i in range(budget)]
                return result
        with patch.object(module,'Journal',GreedyJournal):self.assertEqual(module.advance(self.run,execute=True)['phase'],'awaiting_review')
        contexts=[c for c in FakeJournal.contexts if c['type']=='concept-capture']
        self.assertEqual([c['spec']['output_schema']['properties']['claims']['maxItems'] for c in contexts],[16,16])
        self.assertEqual([[x['source_id'] for x in c['inputs']['new_sources']] for c in contexts],[['sample-a'],['sample-b']])
        self.assertEqual(contexts[0]['inputs']['known_claims'],{})
        self.assertEqual(len(contexts[1]['inputs']['known_claims']['support']['claims']),16)
        self.assertNotIn('sample-b',json.dumps(contexts[0]))
        run,state,m=module.checked(self.run);batch=m['batches'][0]
        shared=module.engine(run/'shared',m,batch);candidate=module.engine(run/'candidate',m,batch)
        self.assertEqual(module.claim_signature(shared),module.claim_signature(candidate))
        _,stored=shared.store.read();jobs=[j for j in stored['jobs'].values() if j['type']=='claim-extract']
        self.assertEqual(len(jobs),2);self.assertEqual(len({j['work_id'] for j in jobs}),2)
        self.assertEqual(len(stored['claims']),32);self.assertEqual(len({c['claim_id'] for c in shared._claims(stored,'support')}),32)
        report=module.load(run/'batch-1/source-capture-report.json')
        self.assertEqual(report['claims_captured'],32);self.assertTrue(report['all_sources_exposed'])
        self.assertGreater(report['result_json_characters'],32000)
        self.assertTrue(all(unit['result_json_characters']<=32000 for unit in report['units']))
        self.assertEqual(report['fenced_submissions'],4);self.assertEqual(report['capture_units_completed'],2)
        self.assertEqual(len([c for c in FakeJournal.contexts if c['type']=='wiki-maintenance']),1)
        nominations=module.load(run/'batch-1/concept-nominations.json')
        self.assertEqual(nominations[0]['source_ids'],['sample-a','sample-b'])
        self.assertEqual(module.review(self.run,self.receipt())['phase'],'ready_for_readers')

    def test_later_unit_failure_preserves_partial_report_and_blocks_without_skip(self):
        self.set_source_count(3)
        class FailingJournal(FakeJournal):
            def __call__(self,context,*,timeout):
                result=super().__call__(context,timeout=timeout)
                if context['type']=='concept-capture' and context['inputs']['capture_unit']['unit_index']==2:
                    result['claims'][0]['sources'][0]['source_id']='sample-c'
                return result
        with patch.object(module,'Journal',FailingJournal),self.assertRaises(ValueError):module.advance(self.run,execute=True)
        self.assertEqual(module.load(self.run/'state.json')['phase'],'blocked')
        report=module.load(self.run/'batch-1/source-capture-report.json')
        self.assertEqual(report['capture_units_completed'],1);self.assertEqual(report['capture_units_planned'],3)
        self.assertFalse(report['all_sources_exposed']);self.assertEqual(report['claims_captured'],1)
        self.assertEqual(len([c for c in FakeJournal.contexts if c['type']=='concept-capture']),2)
        run,state,m=module.checked(self.run);batch=m['batches'][0]
        self.assertEqual(module.claim_signature(module.engine(run/'shared',m,batch)),module.claim_signature(module.engine(run/'candidate',m,batch)))

    def test_capture_unused_capacity_carries_to_later_unit(self):
        self.set_source_count(2);self.advance()
        contexts=[c for c in FakeJournal.contexts if c['type']=='concept-capture']
        self.assertEqual([c['spec']['output_schema']['properties']['claims']['maxItems'] for c in contexts],[16,31])
        report=module.load(self.run/'batch-1/source-capture-report.json')
        self.assertEqual(report['claims_captured'],2);self.assertTrue(report['matched_claims'])

    def test_cross_unit_future_binding_and_excess_claims_rejected_before_write(self):
        import jsonschema
        entries=self.set_source_count(2);run,state,m=module.checked(self.run);batch=m['batches'][0]
        shared=module.engine(run/'shared',m,batch,writable=True);candidate=module.engine(run/'candidate',m,batch,writable=True)
        archive=module.source_adapter.FrozenArchive(batch['_bundle'],batch['sha256'])
        context=module.capture_context(archive,['sample-a'],shared,1)
        result=FakeJournal(run,state,'codex')(context,timeout=5)
        before=[x.discover_evolution()['revision'] for x in (shared,candidate)]
        future=copy.deepcopy(result);future['claims'][0]['sources']=[{'source_id':'sample-b','revision':entries[1]['revision'],'locator':'line 1'}]
        with self.assertRaises(ValueError):module.accept_capture(future,context,archive,shared,candidate,'batch-1','unit-001')
        result['claims'].append(copy.deepcopy(result['claims'][0]))
        with self.assertRaises(jsonschema.ValidationError):module.accept_capture(result,context,archive,shared,candidate,'batch-1','unit-001')
        self.assertEqual(before,[x.discover_evolution()['revision'] for x in (shared,candidate)])

    def test_compact_known_claims_preserve_corrections_provenance_and_source_gaps(self):
        self.advance();run,state,m=module.checked(self.run);batch=m['batches'][0]
        shared=module.engine(run/'shared',m,batch,writable=True,can_execute=True)
        claim=shared.query_domain('support')['provisional'][0]
        # Archive-backed sources can't cite the user's words: a correction stored as before approval levels.
        from test_evolution import legacy_correction
        legacy_correction(shared,'fixture-correction',claim['claim_id'],{'report':'corrected','tags':['one','one']},'Fixture correction')
        _,stored=shared.store.read();expected=shared._claims(stored,'support')
        compact=module.compact_known_claims(shared,['support'])
        self.assertEqual(compact['support']['claims'],expected)
        self.assertTrue(compact['support']['claims'][0]['protected'])
        self.assertNotIn('evidence',compact['support']['claims'][0]);self.assertNotIn('contract',compact['support'])
        gap={'claim_id':claim['claim_id'],'status':'source_unavailable','sources':[dict(claim['sources'][0],availability='withdrawn',provenance={'discard':'expanded metadata'})]}
        with patch.object(shared,'query_domain',return_value={'matches':[],'provisional':[],'gaps':[gap]}):
            unavailable=module.compact_known_claims(shared,['support'])
        self.assertEqual(unavailable['support']['claims'],[])
        self.assertEqual(unavailable['support']['source_gaps'][0]['sources'][0]['availability'],'withdrawn')
        self.assertNotIn('corrected',json.dumps(unavailable));self.assertNotIn('expanded metadata',json.dumps(unavailable))

    def advance(self):
        with patch.object(module,'Journal',FakeJournal):return module.advance(self.run,execute=True)

    def test_graph_mode_advances_through_fenced_capture_and_reader_snapshot(self):
        from graph_adapter import Graph
        self.manifest['plan']['graph_mode']=True
        class GraphJournal(FakeJournal):
            def __call__(self,context,**kwargs):
                result=super().__call__(context,**kwargs)
                if context['type']=='concept-capture':
                    result['entities']=[{'local_id':'account','label':'Fictional account',
                                         'sources':result['claims'][0]['sources']}]
                    result['claims'][0]['subject']='$entity:account'
                return result
        with patch.object(module,'Journal',GraphJournal):module.advance(self.run,execute=True)
        report=module.load(self.run/'batch-1/source-capture-report.json')
        self.assertTrue(report['units'][0]['matched_entities'])
        self.assertEqual(module.review(self.run,self.receipt())['phase'],'ready_for_readers')
        run,state,m=module.checked(self.run);batch=m['batches'][0]
        graphs=[]
        for arm in ('claims','evolved'):
            engine=module.engine(run/'batch-1'/arm,m,batch)
            graph=Graph(engine);graphs.append(graph.snapshot())
            handle=graph.resolve_entity('Fictional account')['candidates'][0]['entity_id']
            view=engine.query_domain('support',subject=handle)
            self.assertEqual(len(view['matches']+view['provisional']),1)
        self.assertEqual(graphs[0],graphs[1])

    def receipt(self,approve=True):
        cp=self.run/'batch-1';proposal=module.load(cp/'review.json')
        result={'checkpoint':'batch-1','review_sha256':module.prepare.sha(cp/'review.json'),
                'reviewer':'scripted-fixture-reviewer',
                'decisions':[{'candidate_id':c['candidate_id'],'approve':approve,'reason':'Synthetic evidence inspection.',
                              'source_support_reviewed':True,'meaning_preserved':True,'retention_reviewed':True}
                             for c in proposal['candidates']]}
        path=self.root/'review-receipt.json';module.write(path,result);return path

    def test_nonevaluated_checkpoint_advances_after_review(self):
        self.manifest['batches'][0]['evaluate']=False
        self.advance()
        self.assertEqual(module.review(self.run,self.receipt())['phase'],'complete')
        self.assertEqual(module.load(self.run/'state.json')['checkpoint'],1)
        self.assertFalse((self.run/'batch-1/readers').exists())

    def test_long_capture_budget_respects_core_worker_timeout_limit(self):
        self.manifest['plan']['budget']['per_call_seconds']=360
        self.assertEqual(self.advance()['phase'],'awaiting_review')
        self.assertTrue(any(c['type']=='domain-draft' for c in FakeJournal.contexts))

    def test_invalid_native_identifier_is_preserved_privately_without_store_effects(self):
        run,state,m=module.checked(self.run);batch=m['batches'][0]
        shared=module.engine(run/'shared',m,batch,writable=True);candidate=module.engine(run/'candidate',m,batch,writable=True)
        import evolution_worker,jsonschema
        before=[engine.store.read() for engine in (shared,candidate)]
        class InvalidClient:
            last_call={}
            def __init__(self,*args,**kwargs):pass
            def __call__(self,ctx,*,timeout):
                result=FakeJournal(run,state,'codex')(ctx,timeout=timeout)
                result['claims'][0]['predicate']='reportedIssue'
                self.last_call={'client':'fictional','elapsed_seconds':.01}
                return result
        with patch.object(evolution_worker,'NativeAgent',InvalidClient),patch.object(module.client_identity,'verify'),self.assertRaises(jsonschema.ValidationError):
            module.advance(self.run,execute=True)
        folder=run/'reasoning/call-001'
        self.assertEqual(module.load(folder/'rejected-result.json')['claims'][0]['predicate'],'reportedIssue')
        validation=module.load(folder/'schema-validation.json')
        self.assertEqual(validation['validator'],'pattern')
        self.assertEqual(validation['instance_path'],['claims',0,'predicate'])
        self.assertTrue(validation['rejected_result_retained'])
        self.assertNotIn('reportedIssue',json.dumps(validation))
        self.assertFalse((folder/'result.json').exists())
        self.assertEqual(before,[engine.store.read() for engine in (shared,candidate)])
        final=module.load(run/'state.json');self.assertEqual(final['phase'],'blocked');self.assertEqual(final['calls'],1)
        self.assertGreater(final['active_seconds'],0)
        self.assertEqual(module.load(folder/'execution.json')['client'],'fictional')
        self.assertEqual((folder/'rejected-result.json').stat().st_mode&0o777,0o600)

    def test_rejected_result_retention_is_bounded(self):
        run,state,m=module.checked(self.run);module.engine(run/'shared',m,m['batches'][0])
        import evolution_worker,jsonschema
        class OversizedClient:
            last_call={}
            def __init__(self,*args,**kwargs):pass
            def __call__(self,*args,**kwargs):return {'value':'x'*1000}
        ctx={'type':'concept-capture','spec':{'output_schema':{'type':'object','properties':{'value':{'type':'string','maxLength':1}}}},'inputs':{}}
        with patch.object(evolution_worker,'NativeAgent',OversizedClient),patch.object(evolution_worker,'MAX_RESULT_BYTES',128),patch.object(module.client_identity,'verify'):
            journal=module.Journal(run,state,'codex')
            with self.assertRaises(jsonschema.ValidationError):journal(ctx,timeout=1)
        folder=run/'reasoning/call-001';meta=module.load(folder/'schema-validation.json')
        self.assertFalse(meta['rejected_result_retained']);self.assertGreater(meta['result_bytes'],128)
        self.assertFalse((folder/'rejected-result.json').exists());self.assertFalse((folder/'result.json').exists())
        self.assertEqual(module.load(run/'state.json')['calls'],1)

    def test_capture_effective_dates_are_calendar_dates_before_any_store_write(self):
        run,state,m=module.checked(self.run);batch=m['batches'][0]
        shared=module.engine(run/'shared',m,batch,writable=True);candidate=module.engine(run/'candidate',m,batch,writable=True)
        import jsonschema
        archive=module.source_adapter.FrozenArchive(batch['_bundle'],batch['sha256'])
        ctx=module.capture_context(archive,['sample-a'],shared)
        result=FakeJournal(run,state,'codex')(ctx,timeout=1)
        date_schema=ctx['spec']['output_schema']['properties']['claims']['items']['properties']['effective_from']
        self.assertEqual(date_schema['format'],'date');self.assertIn('No timestamps',date_schema['description'])
        before=[engine.store.read() for engine in (shared,candidate)]
        for invalid in ('2026-11-29T02:14:13Z','2026-02-30','20261129','2026-W48-7','0000-01-01'):
            bad=copy.deepcopy(result);bad['claims'][0]['effective_from']=invalid
            with self.subTest(invalid=invalid),self.assertRaises(jsonschema.ValidationError):
                module.accept_capture(bad,ctx,archive,shared,candidate,'batch-1')
        self.assertEqual(before,[engine.store.read() for engine in (shared,candidate)])
        result['claims'][0].update(effective_from='2024-02-29',effective_to=None,
                                  value={'recorded_timestamp':'2026-11-29T02:14:13Z'})
        module.accept_capture(result,ctx,archive,shared,candidate,'batch-1')
        claim=shared.query_domain('support')['provisional'][0]
        self.assertEqual(claim['effective_from'],'2024-02-29')
        self.assertEqual(claim['value']['recorded_timestamp'],'2026-11-29T02:14:13Z')
        self.assertEqual(module.claim_signature(shared),module.claim_signature(candidate))

    def test_capture_schema_requires_one_contiguous_span_per_binding(self):
        import jsonschema
        run,state,m=module.checked(self.run);b=m['batches'][0]
        shared=module.engine(run/'shared',m,b,writable=True)
        archive=module.source_adapter.FrozenArchive(b['_bundle'],b['sha256'])
        ctx=module.capture_context(archive,b['new_source_ids'],shared)
        result=FakeJournal(run,state,'codex')(ctx,timeout=5)
        result['claims'][0]['sources'][0]['locator']='lines 1-1, 2-2'
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(result,ctx['spec']['output_schema'])
        result['claims'][0]['sources']=[dict(result['claims'][0]['sources'][0],locator=loc)
                                      for loc in ('line 1','line 2')]
        jsonschema.validate(result,ctx['spec']['output_schema'])
        self.assertEqual(len(archive.bindings(result['claims'][0]['sources'])),2)

    def test_capture_worker_review_preserve_matched_claims_without_native_calls(self):
        self.assertEqual(module.load(self.run/'state.json')['phase'],'ready')
        with self.assertRaises(PermissionError):module.advance(self.run,execute=False)
        self.assertEqual(self.advance()['phase'],'awaiting_review')
        run,state,m=module.checked(self.run);batch=m['batches'][0]
        candidate=module.engine(run/'candidate',m,batch)
        self.assertEqual(candidate.discover_evolution()['domains'],[])
        self.assertEqual(module.claim_signature(module.engine(run/'shared',m,batch)),module.claim_signature(candidate))
        self.assertEqual({c['type'] for c in FakeJournal.contexts},{'concept-capture','wiki-maintenance','domain-draft','domain-evaluate'})
        self.assertTrue(all('questions' not in context.get('inputs',{}) for context in FakeJournal.contexts))
        self.assertNotIn('grading_key',json.dumps(FakeJournal.contexts))
        self.assertEqual(module.review(self.run,self.receipt())['phase'],'ready_for_readers')
        self.assertEqual(module.engine(run/'candidate',m,batch).discover_evolution()['domains'],['support'])
        self.assertEqual(module.engine(run/'shared',m,batch).discover_evolution()['domains'],[])
        self.assertEqual(module.claim_signature(module.engine(run/'batch-1/claims',m,batch)),
                         module.claim_signature(module.engine(run/'batch-1/evolved',m,batch)))

    def test_directed_capture_uses_fenced_assignments_and_preserves_provenance(self):
        self.advance();run,state,m=module.checked(self.run);b=m['batches'][0]
        for arm in ('shared','candidate'):
            e=module.engine(run/arm,m,b)
            _,stored=e.store.read();claims=e._claims(stored,'support')
            self.assertEqual(claims[0]['capture_method'],'directed')
            self.assertEqual(claims[0]['contributor'],'experiment-capture')
            self.assertEqual(claims[0]['original_authors'],[])
            jobs=[j for j in stored['jobs'].values() if j['type']=='claim-extract']
            self.assertEqual(len(jobs),1);self.assertEqual(jobs[0]['status'],'complete')
            self.assertEqual(jobs[0]['worker'],'experiment-capture')
        report=module.load(run/'batch-1/source-capture-report.json')
        self.assertEqual(report['fenced_submissions'],2)
        self.assertEqual(report['extra_semantic_calls'],0)

    def test_nullable_list_capture_survives_fenced_submission_and_review(self):
        value={'report':'delayed event','resolution':None,'labels':['delay','unverified']}
        class ObjectJournal(FakeJournal):
            def __call__(self,context,*,timeout):
                result=super().__call__(context,timeout=timeout)
                if context['type']=='concept-capture':result['claims'][0]['value']=value
                if context['type']=='domain-draft':
                    result['contract']['predicates']['reported_issue']={
                        'value_type':'object','cardinality':'many','temporal':False,
                        'fields':{'report':'string','resolution':{'type':'string','nullable':True},
                                  'labels':{'type':'array','items':'string','max_items':64}},
                        'required':['report','resolution','labels']}
                return result
        with patch.object(module,'Journal',ObjectJournal):
            self.assertEqual(module.advance(self.run,execute=True)['phase'],'awaiting_review')
        self.assertEqual(module.review(self.run,self.receipt())['phase'],'ready_for_readers')
        run,state,m=module.checked(self.run);b=m['batches'][0]
        shared=module.engine(run/'batch-1/claims',m,b);candidate=module.engine(run/'batch-1/evolved',m,b)
        self.assertEqual(module.claim_signature(shared),module.claim_signature(candidate))
        row=candidate.query_domain('support')['matches'][0]
        self.assertEqual(row['value'],value)
        self.assertEqual(row['capture_method'],'directed')
        self.assertEqual(row['contributor'],'experiment-capture')
        self.assertEqual(row['original_authors'],[])

    def test_capture_schema_is_bounded_and_guidance_keeps_distinct_subjects(self):
        import jsonschema
        run,state,m=module.checked(self.run);b=m['batches'][0]
        e=module.engine(run/'shared',m,b,writable=True)
        archive=module.source_adapter.FrozenArchive(b['_bundle'],b['sha256'])
        ctx=module.capture_context(archive,b['new_source_ids'],e)
        result=FakeJournal(run,state,'codex')(ctx,timeout=5)
        guidance=ctx['spec']['instructions']
        self.assertIn('Preserve distinct entities',guidance)
        self.assertIn('authorship in provenance',guidance)
        self.assertIn('8 total domain names',guidance)
        self.assertIn('32 new claims across all domains',guidance)
        for bad in ({'nested':{'deep':'value'}},{'mixed':['one',2]}, {'too_many':list(range(65))}, ['top-level']):
            result['claims'][0]['value']=bad
            with self.assertRaises(jsonschema.ValidationError):jsonschema.validate(result,ctx['spec']['output_schema'])
        for good in ('report',{'unknown':None,'labels':['one','two'],'active':True}):
            result['claims'][0]['value']=good;jsonschema.validate(result,ctx['spec']['output_schema'])

    def test_failed_candidate_evaluation_is_distinct_from_completed_worker_jobs(self):
        class WrongContractJournal(FakeJournal):
            def __call__(self,context,*,timeout):
                result=super().__call__(context,timeout=timeout)
                if context['type']=='domain-draft':result['contract']['predicates']['reported_issue']['value_type']='number'
                return result
        with patch.object(module,'Journal',WrongContractJournal),self.assertRaisesRegex(ValueError,'Candidate evaluation failed'):
            module.advance(self.run,execute=True)
        state=module.load(self.run/'state.json')
        self.assertEqual(state['phase'],'blocked')
        self.assertEqual(state['failure_category'],'candidate_evaluation_failed')
        report=module.load(self.run/'batch-1/candidate-report.json')
        self.assertEqual(report['by_status']['evaluation_failed'],1)
        self.assertFalse(report['all_evaluations_passed'])
        work=module.load(self.run/'batch-1/worker-report.json')
        self.assertEqual(work['blocked'],0);self.assertEqual(work['rejected'],0)
        run,state,m=module.checked(self.run);e=module.engine(run/'candidate',m,m['batches'][0])
        self.assertEqual(e.discover_evolution()['domains'],[])
        self.assertEqual(len(e.query_domain('support')['provisional']),1)

    def test_invalid_review_cannot_promote_and_correct_receipt_can_resume(self):
        self.advance();path=self.receipt();bad=module.load(path)
        bad['decisions'][0]['source_support_reviewed']=False;module.write(path,bad)
        with self.assertRaises(ValueError):module.review(self.run,path)
        self.assertEqual(module.load(self.run/'state.json')['phase'],'awaiting_review')
        run,state,m=module.checked(self.run)
        self.assertEqual(module.engine(run/'candidate',m,m['batches'][0]).discover_evolution()['domains'],[])
        self.assertEqual(module.review(self.run,self.receipt())['approvals'],1)

    def test_future_source_claim_is_refused_before_either_store_changes(self):
        run,state,m=module.checked(self.run);b=m['batches'][0]
        shared=module.engine(run/'shared',m,b,writable=True);candidate=module.engine(run/'candidate',m,b,writable=True)
        archive=module.source_adapter.FrozenArchive(b['_bundle'],b['sha256'])
        ctx=module.capture_context(archive,b['new_source_ids'],shared)
        result=FakeJournal(run,state,'codex')(ctx,timeout=5)
        result['claims'][0]['sources'][0]['source_id']='future-source'
        before=[e.discover_evolution()['revision'] for e in (shared,candidate)]
        with self.assertRaises(ValueError):module.accept_capture(result,ctx,archive,shared,candidate,'batch-1')
        self.assertEqual(before,[e.discover_evolution()['revision'] for e in (shared,candidate)])

    def test_late_invalid_capture_is_prevalidated_before_any_claim_is_stored(self):
        class LateInvalidJournal(FakeJournal):
            def __call__(self,context,*,timeout):
                result=super().__call__(context,timeout=timeout)
                if context['type']=='concept-capture':
                    bad=copy.deepcopy(result['claims'][0]);bad['predicate']='second_report'
                    bad['sources'][0]['source_id']='future-source';result['claims'].append(bad)
                return result
        with patch.object(module,'Journal',LateInvalidJournal),self.assertRaises(ValueError):
            module.advance(self.run,execute=True)
        self.assertEqual(module.load(self.run/'state.json')['phase'],'blocked')
        run,state,m=module.checked(self.run);b=m['batches'][0]
        shared=module.engine(run/'shared',m,b);candidate=module.engine(run/'candidate',m,b)
        self.assertEqual(module.claim_signature(shared),module.claim_signature(candidate))
        self.assertEqual(len(shared.query_domain('support')['provisional']),0)
        self.assertEqual(candidate.discover_evolution()['domains'],[])
        with self.assertRaises(ValueError):module.advance(self.run,execute=True)

    def test_failure_after_promotion_blocks_attempt_and_preserves_receipt(self):
        self.advance();receipt=self.receipt();run,state,m=module.checked(self.run);b=m['batches'][0]
        reviewer=module.engine(run/'candidate',m,b,writable=True,can_execute=True)
        original=reviewer.review_domain_change
        def interrupted(*args,**kwargs):
            original(*args,**kwargs)
            raise RuntimeError('Synthetic interruption after committed promotion')
        with patch.object(module,'engine',return_value=reviewer),patch.object(reviewer,'review_domain_change',side_effect=interrupted),self.assertRaises(RuntimeError):
            module.review(self.run,receipt)
        self.assertEqual(module.load(self.run/'state.json')['phase'],'blocked')
        self.assertEqual(reviewer.discover_evolution()['domains'],['support'])
        self.assertTrue((self.run/'batch-1/review-receipt.json').is_file())
        with self.assertRaises(ValueError):module.review(self.run,receipt)

    def test_dense_capture_partitions_bindings_without_losing_matched_claims(self):
        body='\n'.join(f'Fictional report {i}.' for i in range(20))
        self.entry.update(text=body,revision=module.source_adapter.sha256(body.encode()))
        path=self.prepared/'prefix.json';module.write(path,{'schema_version':1,'entries':[self.entry]})
        self.manifest['batches'][0]['sha256']=module.prepare.sha(path)
        run,state,m=module.checked(self.run);batch=m['batches'][0]
        shared=module.engine(run/'shared',m,batch,writable=True);candidate=module.engine(run/'candidate',m,batch,writable=True)
        archive=module.source_adapter.FrozenArchive(batch['_bundle'],batch['sha256'])
        context=module.capture_context(archive,batch['new_source_ids'],shared)
        result={'domains':[{'name':'support','rationale':'Fictional reports','source_ids':['sample-a']}],
                'claims':[{'domain':'support','subject':f'Report {i}','predicate':'reported_issue','value':f'issue {i}',
                           'sources':[{'source_id':'sample-a','revision':self.entry['revision'],'locator':f'line {i+1}'}]} for i in range(20)]}
        report=module.accept_capture(result,context,archive,shared,candidate,'batch-1')
        self.assertEqual(report['fenced_submissions'],4)
        self.assertEqual(report['extra_semantic_calls'],0)
        self.assertEqual(len(shared.query_domain('support')['provisional']),20)
        self.assertEqual(module.claim_signature(shared),module.claim_signature(candidate))

    def test_retention_audit_decodes_old_state_receipts_and_excerpt_strings(self):
        self.advance();run,state,m=module.checked(self.run);b=m['batches'][0]
        target=module.engine(run/'candidate',m,b,writable=True)
        excerpt=('A fictional long report must remain only in its source.\n'*5).strip()
        bound={'source_id':'sample-a','revision':self.entry['revision'],'locator':'line 1'}
        saved=target.capture_claim('synthetic-copy','support','Fictional account','unsafe_copy',excerpt,[bound],target.discover_evolution()['revision'])
        reviewer=module.engine(run/'candidate',m,b,writable=True,can_execute=True)
        from test_evolution import legacy_correction
        legacy_correction(reviewer,'synthetic-correction',saved['result']['claim_id'],'short summary','Synthetic correction')
        audit=module.retention_audit(run/'candidate',[dict(self.entry,text=excerpt)])
        self.assertEqual(audit['exact_long_copy_source_ids'],['sample-a'])
        self.assertTrue(audit['semantic_reconstruction_review_required'])

if __name__=='__main__':unittest.main()
