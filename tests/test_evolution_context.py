"""Fictional regressions for bounded work contexts and explicit mixed-value migrations."""
import copy
import json
import unittest
from unittest.mock import patch

import test_evolution as baseline
from evolution import (contract_checked, projected, intern_source_evidence,
                       reference_candidate_evidence, select_active_contract_context, factor_claim_context, compact_query_evidence, digest)


def reconstruct_query(response):
    result=copy.deepcopy(response)
    metadata=result.pop('evidence_metadata');result.pop('evidence_format');result.pop('evidence_note')
    for group in ('matches','provisional'):
        for claim in result.get(group,[]):
            if 'evidence' in claim:
                claim['evidence']=[{**{k:v for k,v in row.items() if k!='_metadata_ref'},
                                    **metadata[row['_metadata_ref']]} for row in claim['evidence']]
    return result


def reconstruct_claims(inputs):
    shared=inputs.get('claim_shared_metadata',{})
    result=[]
    for claim in inputs['claims']:
        assert not set(shared).intersection(claim)
        row={**copy.deepcopy(shared),**copy.deepcopy(claim)}
        if 'source_evidence_indices' in row:
            assert 'sources' not in row
            row['sources']=[{k:inputs['source_evidence'][i][k] for k in ('source_id','revision','locator')}
                            for i in row.pop('source_evidence_indices')]
        result.append(row)
    return result


class ContextTests(unittest.TestCase):
    setUp = baseline.EvolutionTests.setUp
    rev = baseline.EvolutionTests.rev
    op = baseline.EvolutionTests.op
    boot = baseline.EvolutionTests.boot
    claim = baseline.EvolutionTests.claim
    process = baseline.EvolutionTests.process

    def _ready_server_evaluation(self):
        self.boot();self.claim('employer','Example Labs');self.claim('employment',{'organization':'Sample Studio'})
        self.process({'contract':baseline.NEW,'rationale':'Preserve original and new structured claims.'})
        work=next(j for j in self.w.list_evolution_work()['eligible'] if j['type']=='domain-evaluate')['work_id']
        attempt=self.w.claim_evolution_work(self.op(),work)['result']['attempt']
        revision,state=self.e.store.read()
        return work,attempt,revision,copy.deepcopy(state)

    def test_server_evaluation_receipt_avoids_large_reasoning_context_but_runs_full_validation(self):
        work,attempt,revision,state=self._ready_server_evaluation()
        candidate_id=state['jobs'][work]['inputs']['candidate_id']
        self.assertEqual(state['jobs'][work]['spec']['context_format'],'server_evaluation_receipt_v1')
        source_calls=[];original=self.w._sources
        def source(refs,include_content=False):
            source_calls.append(include_content);rows=original(refs,include_content=include_content)
            if include_content:
                for row in rows:row['content']='Large fictional source context. '*6000
            return rows
        with patch.object(self.w,'_sources',side_effect=source):
            context=self.w.get_evolution_work(work,attempt)
            self.assertLess(len(json.dumps(context['inputs'])),2000)
            self.assertFalse(any(source_calls));self.assertNotIn('claims',context['inputs'])
            self.assertNotIn('source_evidence',context['inputs'])
            self.assertEqual(self.e.store.read(),(revision,state))
            legacy=copy.deepcopy(state);legacy['jobs'][work]['inputs']={'candidate_id':candidate_id}
            legacy['jobs'][work]['spec']['context_format']='claim_evidence_refs_v3'
            with patch.object(self.w.store,'read',return_value=(revision,legacy)):
                with self.assertRaisesRegex(ValueError,'context budget'):self.w.get_evolution_work(work,attempt)
            self.assertTrue(any(source_calls));source_calls.clear()
            with self.assertRaisesRegex(ValueError,'another candidate'):
                self.w.submit_evolution_result(self.op(),work,attempt,{'candidate_id':'other'})
            self.assertEqual(self.e.store.read(),(revision,state))
            expected=self.w._validate_candidate(state,state['candidates'][candidate_id])
            result=self.w.submit_evolution_result(self.op(),work,attempt,{'candidate_id':candidate_id})
            self.assertEqual(result['result']['validation'],expected)
            self.assertTrue(expected['passed']);self.assertEqual(expected['claim_count'],2)
            self.assertFalse(any(source_calls))
        _,after=self.e.store.read();self.assertEqual(after['claims'],state['claims'])
        self.assertEqual(after['domains'],state['domains']);self.assertEqual(after['candidates'][candidate_id]['status'],'awaiting_review')

    def test_server_evaluation_receipt_pins_identity_lease_contract_and_source_freshness(self):
        work,attempt,revision,state=self._ready_server_evaluation();candidate_id=state['jobs'][work]['inputs']['candidate_id']
        alterations=[('domain',lambda s:s['candidates'][candidate_id].update(domain='another')),
                     ('status',lambda s:s['candidates'][candidate_id].update(status='superseded')),
                     ('fingerprint',lambda s:s['candidates'][candidate_id].update(base_fingerprint='changed')),
                     ('version',lambda s:s['candidates'][candidate_id].update(base_version=42)),
                     ('boolean-version',lambda s:s['candidates'][candidate_id].update(base_version=True)),
                     ('pin',lambda s:s['jobs'][work]['inputs'].pop('candidate_contract_sha256')),
                     ('cancelled',lambda s:s['jobs'][work].update(status='cancelled')),
                     ('worker',lambda s:s['jobs'][work].update(worker='another-worker')),
                     ('expired',lambda s:s['jobs'][work].update(expires_at=self.tick[0]))]
        for label,alter in alterations:
            changed=copy.deepcopy(state);alter(changed)
            with self.subTest(label=label),patch.object(self.w.store,'read',return_value=(revision,changed)):
                with self.assertRaises(ValueError):self.w.get_evolution_work(work,attempt)
        with patch.object(self.w,'_claims',return_value=[{}]*129):
            with self.assertRaisesRegex(ValueError,'128-claim'):self.w.get_evolution_work(work,attempt)
        wrong_kind=copy.deepcopy(state)
        wrong_kind['jobs'][work].update(type='domain-draft')
        wrong_kind['jobs'][work]['spec'].update(type='domain-draft',version=3)
        with patch.object(self.w.store,'read',return_value=(revision,wrong_kind)):
            with self.assertRaisesRegex(ValueError,'context format'):self.w.get_evolution_work(work,attempt)
        original=self.w._sources
        def changed_source(refs,include_content=False):
            return [dict(row,revision='f'*64) for row in original(refs,include_content=include_content)]
        with patch.object(self.w,'_sources',side_effect=changed_source):
            with self.assertRaisesRegex(ValueError,'stale'):self.w.get_evolution_work(work,attempt)
        self.assertEqual(self.e.store.read(),(revision,state))
        # Altering only a draft contract does not alter the claim fingerprint;
        # its separately pinned digest must therefore reject both read and submit.
        def mutate(s,unused):s['candidates'][candidate_id]['contract']['predicates']['employment']['cardinality']='one'
        self.e.store.transact(self.op(),{},revision,mutate)
        mutated=self.e.store.read()
        self.assertEqual(self.w._fingerprint(mutated[1],'people'),state['candidates'][candidate_id]['base_fingerprint'])
        with self.assertRaisesRegex(ValueError,'contract changed'):self.w.get_evolution_work(work,attempt)
        with self.assertRaisesRegex(ValueError,'contract changed'):
            self.w.submit_evolution_result(self.op(),work,attempt,{'candidate_id':candidate_id})
        self.assertEqual(self.e.store.read(),mutated)

    def test_server_evaluation_receipt_withdrawal_fails_closed_without_exposing_claims(self):
        work,attempt,revision,state=self._ready_server_evaluation();candidate_id=state['jobs'][work]['inputs']['candidate_id']
        self.core.withdraw_input(operation_id='withdraw-server-evaluation',source_id=self.source['source_id'],
            reason='Fictional withdrawal',expected_revision=self.core.store.read()[0])
        with self.assertRaisesRegex(ValueError,'source evidence is unavailable'):self.w.get_evolution_work(work,attempt)
        with self.assertRaisesRegex(ValueError,'source evidence is unavailable'):
            self.w.submit_evolution_result(self.op(),work,attempt,{'candidate_id':candidate_id})
        self.assertEqual(self.e.store.read(),(revision,state))

    def test_extraction_date_contract_matches_calendar_validation_without_timestamp_coercion(self):
        import jsonschema
        self.boot()
        schema=self.e._result_schema('claim-extract')['properties']['claims']['items']['properties']
        for field in ('effective_from','effective_to'):
            for valid in (None,'2024-02-29','2026-11-29','0001-01-01'):
                jsonschema.validate(valid,schema[field],format_checker=jsonschema.FormatChecker())
            for invalid in ('2026-11-29T02:14:13Z','20261129','2026-W48-7','2026-02-29','2026-04-31','0000-01-01',True,12):
                with self.assertRaises(jsonschema.ValidationError):
                    jsonschema.validate(invalid,schema[field],format_checker=jsonschema.FormatChecker())
        before_revision,before=self.e.store.read();before=copy.deepcopy(before)
        for invalid in ('2026-11-29T02:14:13Z','20261129','2026-W48-7','2026-02-29','2026-04-31','0000-01-01'):
            with self.assertRaises(ValueError):self.claim('employer','Example',effective_from=invalid)
            self.assertEqual(self.e.store.read(),(before_revision,before))
        with self.assertRaisesRegex(ValueError,'effective interval'):
            self.claim('employer','Example',effective_from='2026-11-30',effective_to='2026-11-29')
        self.assertEqual(self.e.store.read(),(before_revision,before))
        timestamp='2026-11-29T02:14:13Z'
        claim=self.claim('event',{'observed_at':timestamp},effective_from=None)
        _,state=self.e.store.read();stored=state['claims'][claim]['versions'][-1]
        self.assertEqual(stored['value'],{'observed_at':timestamp});self.assertIsNone(stored['effective_from'])
        self.claim('employer','Leap-day example',effective_from='2024-02-29',effective_to='2024-02-29')
        job=self.e.enqueue_evolution_work(self.op(),'claim-extract','people',[self.source],self.rev())['result']['work_id']
        attempt=self.w.claim_evolution_work(self.op(),job)['result']['attempt']
        context=self.w.get_evolution_work(job,attempt)
        self.assertIn('calendar-valid YYYY-MM-DD',context['spec']['instructions'])
        self.assertIn('never timestamps',context['spec']['instructions'])
        result={'claims':[{'subject':'Rowan','predicate':'event','value':{'observed_at':timestamp},
                           'sources':[self.source],'effective_from':'2026-02-29'}]}
        before_revision,before=self.e.store.read();before=copy.deepcopy(before)
        with self.assertRaises(ValueError):
            self.w.submit_evolution_result(self.op(),job,attempt,result)
        self.assertEqual(self.e.store.read(),(before_revision,before))
        result['claims'][0]['effective_from']=None
        self.w.submit_evolution_result(self.op(),job,attempt,result)
        extracted=self.e.query_domain('people',predicate='event')['provisional']
        self.assertTrue(all(c['value']['observed_at']==timestamp and c['effective_from'] is None for c in extracted))

    def test_compact_query_default_parity_source_withdrawal_and_no_store_mutation(self):
        self.boot();ordinary=self.claim('employer','Example Labs');protected=self.claim('employer','Reported Studio')
        self.e.correct_claim(self.op(),protected,'Corrected Studio','Explicit fictional correction',self.rev(),**baseline.owner_word(self.core))
        before_revision,before=self.e.store.read();before=copy.deepcopy(before)
        core_revision,core_before=self.core.store.read();core_before=copy.deepcopy(core_before)
        full=self.e.query_domain('people');explicit=self.e.query_domain('people',evidence_format='full')
        compact=self.e.query_domain('people',evidence_format='compact_v1')
        self.assertEqual(json.dumps(explicit,ensure_ascii=False),json.dumps(full,ensure_ascii=False))
        self.assertNotIn('evidence_format',full)
        self.assertEqual(reconstruct_query(compact),full)
        self.assertTrue(next(c for c in compact['matches']+compact['provisional'] if c['claim_id']==protected)['protected'])
        self.assertEqual(self.e.store.read(),(before_revision,before))
        self.assertEqual(self.core.store.read(),(core_revision,core_before))
        with patch.object(self.e.store,'read',side_effect=AssertionError('Invalid option must fail before state access')):
            for invalid in (None,True,1,[],{},'compact','compact_v2','FULL'):
                with self.assertRaisesRegex(ValueError,'evidence_format'):
                    self.e.query_domain('people',evidence_format=invalid)
        self.core.withdraw_input(operation_id='withdraw-compact-query',source_id=self.source['source_id'],
            reason='Fictional withdrawal',expected_revision=self.core.store.read()[0])
        full=self.e.query_domain('people');compact=self.e.query_domain('people',evidence_format='compact_v1')
        self.assertEqual(reconstruct_query(compact),full)
        # Only the user's saved words, which the correction rests on, are still cited.
        self.assertEqual([m['title'] for m in compact['evidence_metadata'].values()],['Fictional exchange'])
        self.assertNotIn(ordinary,[c['claim_id'] for c in compact['matches']+compact['provisional']])
        self.assertNotIn('Example Labs',json.dumps(compact))
        self.assertTrue(any(g['claim_id']==ordinary for g in compact['gaps']))
        self.assertEqual(self.e.store.read(),(before_revision,before))

    def test_scalar_only_migration_preserves_mixed_values_and_legacy_behavior(self):
        self.boot()
        scalar=self.claim('employer','Example Labs')
        value={'organization':'Sample Studio','role':'advisor'}
        structured=self.claim('employer',value)
        value={**value,'role':'reviewed advisor'}
        self.e.correct_claim(self.op(),structured,value,'Explicit fictional user correction',self.rev(),**baseline.owner_word(self.core))
        guarded=copy.deepcopy(baseline.NEW)
        guarded['migrations']['employer']['wrap_scalars_only']=True
        _,before=self.e.store.read();before_claims=copy.deepcopy(before['claims'])
        self.process({'contract':guarded,'rationale':'Wrap scalars without nesting existing objects.'})
        candidate=next(c['candidate_id'] for c in self.e.discover_evolution()['candidates'] if c['status']=='drafted')
        evaluated=self.process({'candidate_id':candidate})
        self.assertTrue(evaluated['result']['validation']['passed'])
        self.e.review_domain_change(self.op(),candidate,True,'Reviewed fictional mixed-value preservation',self.rev())
        _,after=self.e.store.read();self.assertEqual(after['claims'],before_claims)
        self.assertEqual(after['evolution_format'],3)
        view={c['claim_id']:c for c in self.e.query_domain('people')['matches']}
        self.assertEqual(view[scalar]['value'],{'organization':'Example Labs'})
        self.assertEqual(view[structured]['value'],value)
        self.assertTrue(view[structured]['protected'])
        self.assertEqual(len(after['claims'][structured]['versions']),2)
        self.e.rollback_domain(self.op(),'people',1,'Restore legacy string contract',self.rev())
        provisional={c['claim_id']:c for c in self.e.query_domain('people')['provisional']}
        self.assertEqual(provisional[structured]['value'],value)
        _,rolled=self.e.store.read();self.assertEqual(rolled['claims'],before_claims)
        for malformed in ({'organization':'Example','extra':'not declared'}, {'organization':{'nested':'bad'}}):
            _,reason=projected({'predicate':'employer','value':malformed},guarded)
            self.assertEqual(reason,'object_fields')
        for original,field in ((None,{'type':'string','nullable':True}), (['a','a'],{'type':'array','items':'string','max_items':4})):
            legacy=copy.deepcopy(baseline.NEW);legacy['predicates']['employment']['fields']['organization']=field
            old,reason=projected({'predicate':'employer','value':original},legacy)
            self.assertIsNone(reason);self.assertEqual(old['value'],{'organization':original})
            legacy['migrations']['employer']['wrap_scalars_only']=True
            new,reason=projected({'predicate':'employer','value':original},legacy)
            self.assertEqual(reason,'value_type');self.assertEqual(new['value'],original)

    def test_scalar_only_wrap_requires_explicit_valid_mode_and_v3_assignment(self):
        import jsonschema
        guarded=copy.deepcopy(baseline.NEW);guarded['migrations']['employer']['wrap_scalars_only']=True
        self.assertEqual(contract_checked(guarded),guarded)
        jsonschema.validate({'contract':guarded,'rationale':'fixture'},self.e._result_schema('domain-draft'))
        for flag in (False,1,None,'true'):
            bad=copy.deepcopy(guarded);bad['migrations']['employer']['wrap_scalars_only']=flag
            with self.assertRaises(ValueError):contract_checked(bad)
        bad=copy.deepcopy(guarded);del bad['migrations']['employer']['wrap']
        with self.assertRaises(ValueError):contract_checked(bad)
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate({'contract':bad,'rationale':'fixture'},self.e._result_schema('domain-draft'))
        self.boot();self.claim('employment',{'organization':'Example'})
        work=self.w.list_evolution_work()['eligible'][0]['work_id']
        def downgrade(state,revision):
            state['jobs'][work]['spec']['version']=2
            state['jobs'][work]['spec'].pop('context_format',None)
        self.e.store.transact('fixture-v2',{},self.rev(),downgrade)
        attempt=self.w.claim_evolution_work(self.op(),work)['result']['attempt']
        with self.assertRaisesRegex(ValueError,'version 3'):
            self.w.submit_evolution_result(self.op(),work,attempt,{'contract':guarded,'rationale':'Not valid for pinned v2.'})
        self.w.submit_evolution_result(self.op(),work,attempt,{'contract':baseline.NEW,'rationale':'Existing v2 semantics retained.'})

    def test_compact_drafting_context_retains_29_claims_and_36_evidence_spans(self):
        saved=self.core.capture_input(operation_id='many-lines',title='Fictional inventory observations',input_type='observation',
            content='\n'.join(f'Fictional source line {i}: an attributed observation.' for i in range(1,37)),
            author='Fixture author',captured='2026-12-03',coverage='full',tags=['fixture'],expected_revision=self.core.discover()['revision'])
        bindings=[{'source_id':saved['result']['source_id'],'revision':saved['revision'],'locator':f'line {i}'} for i in range(1,37)]
        claims=[{'subject':f'fixture-{i}','predicate':'observation',
                 'value':{'label':f'item-{i}','owner':None,'labels':['reported','reported']},
                 'sources':[bindings[i]]+([bindings[29+i]] if i<7 else [])} for i in range(29)]
        for group in (claims[:9],claims[9:25],claims[25:]):
            assigned=[source for claim in group for source in claim['sources']]
            work=self.e.enqueue_evolution_work(self.op(),'claim-extract','possessions',assigned,self.rev())['result']['work_id']
            attempt=self.w.claim_evolution_work(self.op(),work)['result']['attempt']
            self.w.submit_evolution_result(self.op(),work,attempt,{'claims':group})
        job=self.w.list_evolution_work()['eligible'][0]['work_id']
        attempt=self.w.claim_evolution_work(self.op(),job)['result']['attempt']
        sources=self.w._sources
        def rich_sources(*args,**kwargs):
            rows=sources(*args,**kwargs)
            for row in rows:row['provenance']={'fixture':'Bounded attributed snapshot provenance. '*32}
            return rows
        with patch.object(self.w,'_sources',side_effect=rich_sources):
            context=self.w.get_evolution_work(job,attempt)
            inputs=context['inputs'];self.assertEqual(inputs['context_format'],'claim_evidence_refs_v3')
            self.assertEqual(len(inputs['claims']),29);self.assertEqual(len(inputs['model_gaps']),29)
            self.assertEqual(len(inputs['source_evidence']),36)
            self.assertEqual(len(inputs['candidate']['source_evidence_indices']),36)
            self.assertEqual([{k:inputs['source_evidence'][i][k] for k in ('source_id','revision','locator')}
                              for i in inputs['candidate']['source_evidence_indices']],
                             [{k:r[k] for k in ('source_id','revision','locator')} for r in inputs['source_evidence']])
            self.assertLess(len(json.dumps(inputs,ensure_ascii=False)),120000)
            _,state=self.e.store.read();self.assertEqual(reconstruct_claims(inputs),self.e._claims(state,'possessions'))
            _,provisional,_=self.w._view(state,'possessions')
            full={c['claim_id']:c for c in reconstruct_claims(inputs)}
            for gap,original in zip(inputs['model_gaps'],provisional):
                reconstructed={**full[gap['claim_id']],**gap['projection'],'reason':gap['reason']}
                self.assertEqual(reconstructed,{k:v for k,v in original.items() if k!='evidence'})
            self.assertEqual({(x['source_id'],x['revision'],x['locator']) for x in inputs['source_evidence']},
                             {(x['source_id'],x['revision'],x['locator']) for x in bindings})
            self.assertTrue(all(x['author']=='Fixture author' and x['provenance'] for x in inputs['source_evidence_metadata'].values()))
            reconstructed_evidence=[{**inputs['source_evidence_metadata'][row['metadata_ref']],
                **{k:v for k,v in row.items() if k!='metadata_ref'}} for row in inputs['source_evidence']]
            self.assertTrue(all(x['author']=='Fixture author' and x['provenance'] for x in reconstructed_evidence))
            revision,legacy=self.w.store.read();legacy=copy.deepcopy(legacy)
            legacy['jobs'][job]['spec']['context_format']='claim_evidence_refs_v2'
            with patch.object(self.w.store,'read',return_value=(revision,legacy)):
                previous=self.w.get_evolution_work(job,attempt)['inputs']
                self.assertEqual(previous['claims'],reconstruct_claims(inputs))
                self.assertNotIn('claim_shared_metadata',previous)
                self.assertTrue(all('sources' in row for row in previous['claims']))
            legacy['jobs'][job]['spec']['context_format']='claim_evidence_refs_v1'
            with patch.object(self.w.store,'read',return_value=(revision,legacy)):
                prior=self.w.get_evolution_work(job,attempt)['inputs']
                self.assertEqual(prior['source_evidence'],reconstructed_evidence)
                self.assertIn('source_bindings',prior['candidate'])
                self.assertNotIn('source_evidence_indices',prior['candidate'])
                self.assertNotIn('source_evidence_metadata',prior)
            legacy['jobs'][job]['spec'].pop('context_format');legacy['jobs'][job]['spec']['version']=2
            with patch.object(self.w.store,'read',return_value=(revision,legacy)):
                with self.assertRaisesRegex(ValueError,'context budget'):
                    self.w.get_evolution_work(job,attempt)

    def test_compact_gap_keeps_projection_deltas_and_withholds_withdrawn_values(self):
        self.e.bootstrap_domain(self.op(),'people',baseline.NEW,'Existing legacy wrapping contract',self.rev())
        claim=self.claim('employer',{'organization':'Example','role':'advisor'})
        work=self.w.list_evolution_work()['eligible'][0]['work_id']
        attempt=self.w.claim_evolution_work(self.op(),work)['result']['attempt']
        inputs=self.w.get_evolution_work(work,attempt)['inputs'];gap=inputs['model_gaps'][0]
        self.assertEqual(gap['claim_id'],claim)
        self.assertEqual(gap['projection']['predicate'],'employment')
        self.assertEqual(gap['projection']['value'],{'organization':{'organization':'Example','role':'advisor'}})
        self.core.withdraw_input(operation_id='withdraw-context',source_id=self.source['source_id'],reason='fixture withdrawal',
                                 expected_revision=self.core.store.read()[0])
        withdrawn=self.w.get_evolution_work(work,attempt)['inputs']
        self.assertEqual(withdrawn['claims'],[]);self.assertEqual(withdrawn['model_gaps'],[])
        self.assertNotIn('advisor',json.dumps(withdrawn))
        self.assertTrue(withdrawn['source_gaps'])

    def test_metadata_context_preserves_49_claims_50_spans_under_same_cap(self):
        # Exercise the real context assembler with a bounded in-memory source
        # adapter; large evidence fixtures do not need dozens of Git writes.
        bindings=[{'source_id':f'fixture-source-{i%6}','revision':str(i%6)*64,
                   'locator':f'line {i+1}'} for i in range(50)]
        evidence=[{**binding,'content':f'Fictional observation at span {i}.',
                   'author':f'Fixture author {i%6}','availability':'available',
                   'provenance':{'source_kind':'fictional_snapshot','scope':f'source-{i%6}',
                                 'note':'Preserve attributed verification and source scope. '*32},
                   'verification':{'status':'agent_reported','independent':False}}
                  for i,binding in enumerate(bindings)]
        claims=[{'claim_id':f'claim-{i}','domain':'possessions','subject':f'fixture-{i}',
                 'predicate':'observation','value':{'label':f'item-{i}','reported_note':'A bounded fictional observation. '*4},
                 'sources':[bindings[i]]+([bindings[49]] if i==48 else []),
                 'origin':'agent_derived','original_authors':[f'Fixture author {i%6}'],
                 'capture_method':'directed','contributor':'fixture-worker','protected':False,
                 'effective_from':None,'effective_to':None,'version':1} for i in range(49)]
        gaps=[{**copy.deepcopy(claim),'reason':'undeclared_predicate','evidence':[evidence[i+42]]}
              for i,claim in enumerate(claims[42:])]
        candidate={'candidate_id':'candidate-fixture','domain':'possessions','source_bindings':bindings}
        job={'work_id':'work-fixture','type':'domain-draft','domain':'possessions','inputs':{'candidate_id':'candidate-fixture'},
             'spec':{'type':'domain-draft','version':3,'context_format':'claim_evidence_refs_v2'},
             'status':'claimed','worker':'worker-a','attempt':1,'expires_at':1000,'checkpoint':None}
        state={'jobs':{'work-fixture':job},'candidates':{'candidate-fixture':candidate}}
        by_binding={(x['source_id'],x['revision'],x['locator']):x for x in evidence}
        def sources(refs,include_content=False):
            return [copy.deepcopy(by_binding[(r['source_id'],r['revision'],r['locator'])]) for r in refs]
        active={'version':1,'contract':{'predicates':{}},'validation':{'historical_review':'Fictional validation context. '*500}}
        with patch.object(self.w.store,'read',return_value=('fixture-revision',state)), \
             patch.object(self.w,'_claims',return_value=claims), \
             patch.object(self.w,'_view',return_value=(claims[:42],gaps,[])), \
             patch.object(self.w,'_sources',side_effect=sources), \
             patch.object(self.w,'_public_candidate',side_effect=copy.deepcopy), \
             patch.object(self.w,'_public_contract',return_value=active):
            context=self.w.get_evolution_work('work-fixture',1)['inputs']
            self.assertEqual(context['claims'],claims)
            self.assertEqual(len(context['source_evidence']),50)
            self.assertEqual(len(context['source_evidence_metadata']),6)
            reconstructed=[{**context['source_evidence_metadata'][row['metadata_ref']],
                            **{k:v for k,v in row.items() if k!='metadata_ref'}} for row in context['source_evidence']]
            self.assertEqual(reconstructed,evidence)
            self.assertLess(len(json.dumps(context,ensure_ascii=False)),120000)
            legacy_context={**copy.deepcopy(context),'source_evidence':evidence}
            legacy_context.pop('source_evidence_metadata')
            self.assertGreater(len(json.dumps(legacy_context,ensure_ascii=False)),120000)
            job['spec']['context_format']='claim_evidence_refs_v1'
            with self.assertRaisesRegex(ValueError,'context budget'):
                self.w.get_evolution_work('work-fixture',1)
            job['spec']['context_format']='unknown-future-format'
            with self.assertRaisesRegex(ValueError,'context format'):
                self.w.get_evolution_work('work-fixture',1)

    def test_current_context_references_historical_validation_without_changing_state(self):
        self.boot();self.claim('employment',{'organization':'Example'})
        self.process({'contract':baseline.NEW,'rationale':'Fictional structured relationship.'})
        first=next(c['candidate_id'] for c in self.e.discover_evolution()['candidates'] if c['status']=='drafted')
        self.process({'candidate_id':first})
        self.e.review_domain_change(self.op(),first,True,'Reviewed original fixture',self.rev())
        self.claim('employment',{'organization':'Second Example','note':'A new field'})
        job=self.w.list_evolution_work()['eligible'][0]['work_id']
        attempt=self.w.claim_evolution_work(self.op(),job)['result']['attempt']
        revision,before=self.e.store.read();before=copy.deepcopy(before)
        fingerprint=self.e._fingerprint(before,'people')
        inputs=self.w.get_evolution_work(job,attempt)['inputs']
        active=self.e._active(before,'people');history=inputs['active_contract_context']
        self.assertEqual(inputs['active_contract'],{k:v for k,v in active.items() if k!='validation'})
        self.assertEqual(history['omitted_fields'],['validation'])
        self.assertEqual(history['version'],active['version']);self.assertEqual(history['candidate_id'],first)
        self.assertEqual(history['historical_validation_sha256'],digest(active['validation']))
        self.assertEqual(history['retrieval']['stable_selection'],
                         {'collection':'candidates','candidate_id':first,'field':'validation'})
        after_revision,after=self.e.store.read()
        self.assertEqual(after_revision,revision);self.assertEqual(after,before)
        self.assertEqual(self.e._fingerprint(after,'people'),fingerprint)
        self.assertEqual(reconstruct_claims(inputs),self.e._claims(before,'people'))
        references=[{key:inputs['source_evidence'][i][key] for key in ('source_id','revision','locator')}
                    for i in inputs['candidate']['source_evidence_indices']]
        self.assertEqual(references,list({digest(b):b for b in before['candidates'][inputs['candidate']['candidate_id']]['source_bindings']}.values()))
        # A future promotion changes the active pointer; the saved candidate
        # reference must still identify exactly the omitted historical report.
        richer=copy.deepcopy(baseline.NEW);richer['predicates']['employment']['fields']['note']='string'
        self.w.submit_evolution_result(self.op(),job,attempt,{'contract':richer,'rationale':'Retain the new field.'})
        second=inputs['candidate']['candidate_id'];self.process({'candidate_id':second})
        self.e.review_domain_change(self.op(),second,True,'Reviewed updated fixture',self.rev())
        discovery=self.e.discover_evolution('people')
        self.assertNotEqual(discovery['contracts']['people']['version'],history['version'])
        prior=next(c for c in discovery['candidates'] if c['candidate_id']==first)
        self.assertEqual(digest(prior['validation']),history['historical_validation_sha256'])

    def test_legacy_formats_read_and_upgrade_only_on_write(self):
        self.boot()
        for legacy in (1,2):
            self.e.store.transact(self.op(),{},self.rev(),lambda state,revision:state.update(evolution_format=legacy))
            _,state=self.e.store.read();self.assertEqual(state['evolution_format'],legacy)
            self.claim('employer',f'Example {legacy}')
            _,state=self.e.store.read();self.assertEqual(state['evolution_format'],3)


class EvidenceMetadataTests(unittest.TestCase):
    def test_query_compaction_preserves_exact_authority_metadata_duplicates_and_original_reference_fields(self):
        source={'source_id':'fictional-source','revision':'a'*64,'locator':'line 1','availability':'available',
                'author':'Fixture author','provenance':{'origin':'source_authored','note':'Repeated provenance. '*20},
                'authority':{'scope':'what_source_records'},'verification':'agent_reported',
                '_metadata_ref':'original-source-metadata-field'}
        different={**copy.deepcopy(source),'locator':'line 2','authority':{'scope':'independently_checked'}}
        full={'revision':'fixture','domain':'fixture','contract':{'version':2,'validation':{'history':'unchanged'}},
              'matches':[{'claim_id':'claim-a','value':{'n':None,'b':False,'list':['same','same']},
                          'protected':True,'original_authors':['Human'],'evidence':[source,different,source]},
                         {'claim_id':'claim-b','value':'Another','evidence':[dict(source,author='Other author')]}],
              'provisional':[{'claim_id':'claim-c','reason':'undeclared_predicate','evidence':[]}],
              'gaps':[{'claim_id':'unavailable','sources':[{'source_id':'withdrawn','availability':'withdrawn'}]}]}
        before=copy.deepcopy(full);compact=compact_query_evidence(full)
        self.assertEqual(reconstruct_query(compact),full);self.assertEqual(full,before)
        self.assertEqual(len(compact['evidence_metadata']),2)
        self.assertEqual(compact['contract'],full['contract']);self.assertEqual(compact['gaps'],full['gaps'])
        rows=compact['matches'][0]['evidence']
        self.assertEqual(rows[0]['_metadata_ref'],rows[2]['_metadata_ref'])
        self.assertNotEqual(rows[0]['_metadata_ref'],rows[1]['_metadata_ref'])
        for old,new in zip(full['matches'][0]['evidence'],rows):
            self.assertEqual({k:old[k] for k in ('source_id','revision','locator','availability','author')},
                             {k:new[k] for k in ('source_id','revision','locator','availability','author')})
        self.assertNotIn('withdrawn',json.dumps(compact['evidence_metadata']))
        compact['evidence_metadata'][rows[0]['_metadata_ref']]['provenance']['origin']='copy-only-change'
        self.assertEqual(full,before)
        with patch('evolution.digest',return_value='collision'):
            with self.assertRaisesRegex(ValueError,'collision'):compact_query_evidence(full)

    def test_claim_factoring_preserves_mixed_metadata_bindings_and_inputs_exactly(self):
        one={'source_id':'s1','revision':'a'*64,'locator':'line 1'}
        two={'source_id':'s2','revision':'b'*64,'locator':'line 2'}
        evidence=[{**one,'content':'One','metadata_ref':'m1'},{**two,'content':'Two','metadata_ref':'m2'}]
        claims=[{'claim_id':f'claim-{i}','subject':'same-subject','predicate':'observation',
                 'value':{'exact':[None,False,0,'0'],'nested':{'preserve':True}},
                 'sources':[two,one,two], 'capture_method':'directed','contributor':'fixture-worker',
                 'domain':'fixture','origin':'human_authored' if i==0 else 'agent_derived',
                 'original_authors':['Human'] if i==0 else ['Source author'],
                 'protected':i==0,'effective_from':None if i==0 else '2026-12-03',
                 'effective_to':None,'recorded_at':f'2026-12-04T00:00:0{i}Z','version':i+1}
                for i in range(2)]
        before=copy.deepcopy((claims,evidence))
        rows,shared=factor_claim_context(claims,evidence)
        self.assertEqual(set(shared),{'capture_method','contributor','domain','effective_to'})
        self.assertEqual(rows[0]['source_evidence_indices'],[1,0,1])
        self.assertEqual(reconstruct_claims({'claims':rows,'claim_shared_metadata':shared,'source_evidence':evidence}),claims)
        self.assertEqual((claims,evidence),before)
        rows[0]['value']['nested']['preserve']=False
        self.assertEqual((claims,evidence),before)
        for alternative in (evidence[:1],evidence+[dict(evidence[0],metadata_ref='different-authority')]):
            rows,shared=factor_claim_context(claims,alternative)
            self.assertTrue(all('sources' in row and 'source_evidence_indices' not in row for row in rows))
            self.assertEqual(reconstruct_claims({'claims':rows,'claim_shared_metadata':shared,'source_evidence':alternative}),claims)
        extended=copy.deepcopy(claims);extended[0]['sources'][0]['availability']='available'
        rows,shared=factor_claim_context(extended,evidence)
        self.assertIn('sources',rows[0]);self.assertEqual(rows[0]['sources'],extended[0]['sources'])
        self.assertEqual(factor_claim_context([],evidence),([],{}))
        sparse=[{'claim_id':'a','protected':False},{'claim_id':'b','protected':0,'origin':'source_authored'}]
        rows,shared=factor_claim_context(sparse,[])
        self.assertEqual(shared,{});self.assertEqual(rows,sparse)
        collision=[{'claim_id':'a','sources':[one],'source_evidence_indices':['original-field']}]
        rows,shared=factor_claim_context(collision,evidence)
        self.assertEqual(rows,collision);self.assertEqual(shared,{})

    def test_candidate_binding_indices_reconstruct_or_keep_original_on_missing_or_ambiguous_evidence(self):
        one={'source_id':'s1','revision':'a'*64,'locator':'line 1'}
        two={'source_id':'s1','revision':'a'*64,'locator':'lines 2-3'}
        candidate={'candidate_id':'candidate','source_bindings':[two,one,two]}
        evidence=[{**one,'content':'One','metadata_ref':'m1'},{**two,'content':'Two','metadata_ref':'m1'}]
        result=reference_candidate_evidence(candidate,evidence)
        self.assertEqual(result['source_evidence_indices'],[1,0,1])
        self.assertEqual([{k:evidence[i][k] for k in ('source_id','revision','locator')}
                          for i in result['source_evidence_indices']],candidate['source_bindings'])
        for unavailable in (evidence[:1],evidence+[dict(evidence[0],metadata_ref='different-authority')]):
            self.assertEqual(reference_candidate_evidence(candidate,unavailable),candidate)
        extended={**candidate,'source_bindings':[dict(one,availability='available')]}
        self.assertEqual(reference_candidate_evidence(extended,evidence),extended)
        withheld={'candidate_id':'candidate','source_status':'unavailable','details_withheld':True}
        self.assertEqual(reference_candidate_evidence(withheld,evidence),withheld)
        self.assertEqual(reference_candidate_evidence(None,evidence),None)
        self.assertEqual(candidate['source_bindings'],[two,one,two])

    def test_history_selection_requires_exact_stable_report_and_version(self):
        active={'version':2,'candidate_id':'old-candidate','contract':{'predicates':{}},
                'authority':'operator_review','reason':'Reviewed','reviewed_at':'2026-12-04',
                'validation':{'passed':True,'claim_count':4}}
        candidates={'old-candidate':{'promoted_version':2,'validation':copy.deepcopy(active['validation'])}}
        before=copy.deepcopy((active,candidates))
        selected,reference=select_active_contract_context(active,candidates,'fixture')
        self.assertEqual(selected,{k:v for k,v in active.items() if k!='validation'})
        self.assertEqual(reference['historical_validation_sha256'],digest(active['validation']))
        self.assertEqual((active,candidates),before)
        for records in ({},{'old-candidate':{'promoted_version':1,'validation':active['validation']}},
                        {'old-candidate':{'promoted_version':2,'validation':{'passed':False}}}):
            self.assertEqual(select_active_contract_context(active,records,'fixture'),(active,None))
        withheld={'version':2,'candidate_id':'old-candidate','source_status':'unavailable','details_withheld':True}
        self.assertEqual(select_active_contract_context(withheld,candidates,'fixture'),(withheld,None))
        self.assertEqual(select_active_contract_context(None,candidates,'fixture'),(None,None))

    def test_interning_is_lossless_for_same_source_with_different_authority_and_availability(self):
        base={'source_id':'fictional-source','revision':'a'*64,'locator':'line 1','content':'Reported fact.',
              'author':'Fixture author','availability':'available',
              'provenance':{'origin':'source_authored'},
              'authority':{'scope':'what_source_records'},'verification':'agent_reported'}
        original=[base,{**copy.deepcopy(base),'locator':'line 2','content':'Another recorded fact.'},
                  {**copy.deepcopy(base),'locator':'line 3','authority':{'scope':'independently_checked'},
                   'verification':'independently_verified'},
                  {k:v for k,v in {**copy.deepcopy(base),'locator':'line 4','availability':'withdrawn'}.items()
                   if k not in ('content','author')},
                  {**copy.deepcopy(base),'locator':'line 5','author':'Different fixture author'},
                  {**copy.deepcopy(base),'locator':'line 6','metadata_ref':'original-source-field'}]
        before=copy.deepcopy(original)
        rows,metadata=intern_source_evidence(original)
        self.assertEqual(len(rows),6);self.assertEqual(len(metadata),5)
        self.assertEqual(rows[0]['metadata_ref'],rows[1]['metadata_ref'])
        self.assertEqual(len({rows[i]['metadata_ref'] for i in (0,2,3,4)}),4)
        reconstructed=[{**metadata[row['metadata_ref']],**{k:v for k,v in row.items() if k!='metadata_ref'}} for row in rows]
        self.assertEqual(reconstructed,original);self.assertEqual(original,before)
        self.assertNotIn('content',rows[3]);self.assertNotIn('author',metadata[rows[3]['metadata_ref']])
        self.assertEqual(reconstructed[5]['metadata_ref'],'original-source-field')
        metadata[rows[0]['metadata_ref']]['provenance']['origin']='changed only in copy'
        self.assertEqual(original,before)


if __name__=='__main__':unittest.main()
