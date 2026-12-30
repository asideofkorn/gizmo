"""Bounded ontology evolution uses fictional sources and isolated Git workspaces."""
import concurrent.futures
import copy
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
import uuid
from unittest.mock import patch

from core import Core
from evolution import Evolution, contract_checked, projected
import evolution_worker
import read_session
from store import Conflict


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True)


OLD = {'predicates': {'employer': {'value_type': 'string', 'cardinality': 'one', 'temporal': False}}}
NEW = {'predicates': {'employment': {'value_type': 'object', 'fields': {'organization': 'string', 'role': 'string'},
                                    'required': ['organization'], 'cardinality': 'many', 'temporal': True}},
       'migrations': {'employer': {'predicate': 'employment', 'wrap': 'organization'}}}


def owner_word(core, words='Fixture agent: Should I change it? Fictional owner: Yes, change it.', person=None):
    """The user's explicit approval for a claim change: their saved words and their entity handle (DR-027)."""
    count = uuid.uuid4().hex[:12]
    saved = core.capture_input(operation_id=f'owner-word-{count}', title='Fictional exchange', input_type='observation',
        content=words, author='Fictional owner', captured='2026-12-05', coverage='full', tags=['fixture'],
        expected_revision=core.discover()['revision'], trust='trusted')
    if person is None:
        # The person has a source of their own, so withdrawing one exchange leaves the handle in place.
        about = core.capture_input(operation_id=f'owner-about-{count}', title='Fictional owner', input_type='observation',
            content='Fictional owner keeps this workspace.', author='Fictional owner', captured='2026-12-05',
            coverage='full', tags=['fixture'], expected_revision=core.discover()['revision'])
        person = core.capture_entity(operation_id=f'owner-{count}', label='Fictional owner', kind='person',
            sources=[about['result']['source_id']], expected_revision=core.discover()['revision'])['result']['entity_id']
    return {'approved_by': person, 'approval_sources': [
        {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}]}


def legacy_correction(engine, operation_id, claim_id, value, reason):
    """Save a correction as correct_claim did before approval levels: protected, without sources or approval.
    Stored claims in this form must keep working; engine needs the operator profile."""
    def apply(state, _):
        row = state['claims'][claim_id]; previous = row['versions'][-1]
        kept = {k: v for k, v in previous.items() if k not in ('approval', 'approved_by', 'approval_sources',
                                                             'field_updates', 'base_sources', 'date_evidence')}
        row['versions'].append({**copy.deepcopy(kept), 'version': previous['version'] + 1, 'value': copy.deepcopy(value),
            'origin': 'human_reported', 'protected': True, 'reason': reason, 'contributor': 'operator_review',
            'capture_method': 'explicit_correction', 'sources': [], 'original_authors': [],
            'basis': {'kind': 'explicit_user_correction', 'reason': reason}})
        return {'claim_id': claim_id, 'version': previous['version'] + 1, 'protected': True}
    return engine._write(operation_id, {'method': 'fixture-legacy-correction', 'claim_id': claim_id, 'value': value,
                                        'reason': reason}, engine.discover_evolution(include_details=False)['revision'],
                         apply, review=True)


class EvolutionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name); (self.root / '.gizmo-workspace').touch()
        git(self.root, 'init', '-q'); git(self.root, 'add', '.')
        git(self.root, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'seed')
        self.core = Core(self.root, writable=True)
        self.tick = [10.0]
        self.e = Evolution(self.root, writable=True, can_execute=True, clock=lambda: self.tick[0])
        self.w = Evolution(self.root, writable=True, worker_id='worker-a', clock=lambda: self.tick[0])
        self.n = 0
        r = self.core.capture_input(operation_id='input', title='Fictional evidence', input_type='observation',
            content='Rowan works at Example Labs. Rowan also works at Sample Studio as an advisor.',
            author='Fixture source', captured='2026-12-03', coverage='full', tags=['fixture'],
            expected_revision=self.core.discover()['revision'])
        self.source = {'source_id': r['result']['source_id'], 'revision': r['revision'], 'locator': 'lines 1-1'}

    def rev(self): return self.e.discover_evolution()['revision']
    def op(self): self.n += 1; return 'op-' + str(self.n)
    def boot(self): return self.e.bootstrap_domain(self.op(), 'people', OLD, 'reviewed initial contract', self.rev())
    def claim(self, predicate, value, **kwargs):
        return self.e.capture_claim(self.op(), 'people', 'Rowan', predicate, value, [self.source], self.rev(), **kwargs)['result']['claim_id']
    def process(self, result):
        job = self.w.list_evolution_work()['eligible'][0]
        attempt = self.w.claim_evolution_work(self.op(), job['work_id'])['result']['attempt']
        return self.w.submit_evolution_result(self.op(), job['work_id'], attempt, result)
    def candidate(self):
        self.process({'contract': NEW, 'rationale': 'Concurrent dated roles need explicit relationships.'})
        candidate = self.e.discover_evolution()['candidates'][-1]['candidate_id']
        self.process({'candidate_id': candidate})
        return candidate

    def test_reads_past_the_cache_budget_load_each_scope_once(self):
        """The loaded state outgrowing the byte budget must not reload the workspace on every check."""
        import read_session
        import request_metrics
        self.boot()
        for n in range(4): self.claim('employer', f'Example Labs {n}')
        def measure(read, **limits):
            attempt = request_metrics.Attempt('fixture'); token = request_metrics.CURRENT.set(attempt)
            try:
                # Each request loads for itself here: what one request keeps, not what PostgreSQL reads reuse between them.
                with patch.dict('os.environ', GIZMO_SNAPSHOT_CACHE_MB='0'), patch.multiple(read_session, **{'MAX_BYTES': read_session.MAX_BYTES, **limits}), read_session.scope():
                    return read(), attempt.counts
            finally: request_metrics.CURRENT.reset(token)
        for name, read in (('query_domain', lambda: self.e.query_domain('people')),
                           ('get_context', lambda: self.core.get_context('Example Labs'))):
            answer, normal = measure(read)
            self.assertEqual(normal['state_loads'], 2, name)  # Core and evolution
            self.assertGreaterEqual(normal['state_reads'], 2, name)
            for limits in ({'MAX_BYTES': 1}, {'MAX_ENTRIES': 0}):
                with self.subTest(name, **limits):
                    same, counts = measure(read, **limits)
                    self.assertEqual(same, answer)
                    self.assertGreater(counts['cache_budget_skips'], 0)  # evidence and files are still bounded
                    for category in read_session.PINNED:
                        self.assertEqual(counts[category + '_cache_misses'], normal[category + '_cache_misses'], category)
                    self.assertEqual(counts['state_loads'], 2)

    def test_nullable_and_bounded_lists_survive_review_correction_and_rollback(self):
        self.boot(); original=self.claim('employer','Example Labs')
        value={'organization':'Sample Studio','assigned_owner':None,'labels':['reported','question']}
        captured=self.claim('employment',value)
        rich=copy.deepcopy(NEW)
        rich['predicates']['employment']['fields'].update(
            assigned_owner={'type':'string','nullable':True},
            labels={'type':'array','items':'string','max_items':4})
        _,before=self.e.store.read();before_claims=copy.deepcopy(before['claims'])
        self.process({'contract':rich,'rationale':'Preserve explicit unknown owner and ordered labels without coercion.'})
        candidate=next(c['candidate_id'] for c in self.e.discover_evolution()['candidates'] if c['status']=='drafted')
        evaluated=self.process({'candidate_id':candidate})
        self.assertTrue(evaluated['result']['validation']['passed'])
        self.e.review_domain_change(self.op(),candidate,True,'Reviewed fictional preservation',self.rev())
        _,promoted=self.e.store.read();self.assertEqual(promoted['claims'],before_claims)
        matches={c['claim_id']:c for c in self.e.query_domain('people')['matches']}
        self.assertEqual(matches[captured]['value'],value)
        self.assertEqual(matches[original]['value'],{'organization':'Example Labs'})
        corrected={**value,'labels':['reviewed','reported','reviewed']}
        self.e.correct_claim(self.op(),captured,corrected,'User corrected the list while retaining unknown owner',self.rev(),**owner_word(self.core))
        later=self.claim('employment',{'organization':'Third Example','assigned_owner':None,'labels':[]})
        self.e.rollback_domain(self.op(),'people',1,'Restore previous view without dropping object claims',self.rev())
        view=self.e.query_domain('people');provisional={c['claim_id']:c for c in view['provisional']}
        self.assertEqual(provisional[captured]['value'],corrected)
        self.assertTrue(provisional[captured]['protected']);self.assertIn(later,provisional)
        self.e.rollback_domain(self.op(),'people',2,'Restore reviewed rich projection',self.rev())
        restored={c['claim_id']:c for c in self.e.query_domain('people')['matches']}
        self.assertEqual(restored[captured]['value'],corrected)
        _,after=self.e.store.read()
        self.assertEqual(after['claims'][captured]['versions'][0],before_claims[captured]['versions'][0])
        self.assertEqual(len(after['claims'][captured]['versions']),2)

    def test_field_descriptors_refuse_unbounded_recursive_or_executable_types(self):
        malformed=(
            {}, {'type':'object'}, {'type':'string','nullable':1}, {'type':'string','max_items':4},
            {'type':'string','validator':'run'}, {'type':'array','items':'string'},
            {'type':'array','items':'object','max_items':4},
            {'type':'array','items':{'type':'string','nullable':True},'max_items':4},
            {'type':'array','items':'array','max_items':4},
            {'type':'array','items':'string','max_items':0},
            {'type':'array','items':'string','max_items':65},
            {'type':'array','items':'string','max_items':True},
            {'type':'array','items':'string','max_items':2.5},
            {'type':'array','items':'string','max_items':4,'additionalProperties':True},
        )
        for descriptor in malformed:
            contract={'predicates':{'note':{'value_type':'object','fields':{'detail':descriptor},
                                          'cardinality':'many','temporal':False}}}
            with self.subTest(descriptor=descriptor),self.assertRaises(ValueError):contract_checked(contract)
        self.assertEqual(contract_checked(OLD),OLD)
        self.assertEqual(contract_checked(NEW),NEW)

    def test_nullable_lists_keep_object_closure_requiredness_and_item_types(self):
        contract=contract_checked({'predicates':{'note':{'value_type':'object','cardinality':'many','temporal':False,
            'fields':{'owner':{'type':'string','nullable':True},
                      'labels':{'type':'array','items':'string','max_items':2},
                      'scores':{'type':'array','items':'number','max_items':2,'nullable':True}},
            'required':['owner','labels']}}})
        for value in ({'owner':None,'labels':[]},{'owner':'Rowan','labels':['a','a'],'scores':None},
                      {'owner':None,'labels':['a'],'scores':[1,2.5]}):
            projected_value,error=projected({'predicate':'note','value':value},contract)
            self.assertIsNone(error);self.assertEqual(projected_value['value'],value)
        for value in ({'labels':[]},{'owner':None,'labels':None},{'owner':None,'labels':['a',None]},
                      {'owner':None,'labels':['a','b','c']},{'owner':None,'labels':[['a']]},
                      {'owner':None,'labels':[],'extra':'no'},{'owner':False,'labels':[]},
                      {'owner':None,'labels':[],'scores':[True]}):
            self.assertEqual(projected({'predicate':'note','value':value},contract)[1],'object_fields')
        closed={'predicates':{'note':{'value_type':'object','cardinality':'many','temporal':False}}}
        self.assertEqual(projected({'predicate':'note','value':{'unmodeled':None}},closed)[1],'object_fields')

    def test_first_new_write_fences_legacy_state_and_future_formats(self):
        self.boot()
        # Reproduce a legacy-format state through the store, without changing claims/contracts.
        self.e.store.transact('fixture-format-one',{},self.rev(),
                              lambda state,revision:state.update(evolution_format=1))
        self.assertEqual(self.e.discover_evolution()['contracts']['people']['version'],1)
        self.claim('employer','Example Labs')
        _,state=self.e.store.read();self.assertEqual(state['evolution_format'],3)
        self.e.store.transact('fixture-future-format',{},self.rev(),
                              lambda state,revision:state.update(evolution_format=999))
        with self.assertRaises(Conflict):self.e.discover_evolution()

    def test_legacy_queued_draft_stays_pinned_and_executes_after_format_upgrade(self):
        import evolution_worker
        self.boot();self.claim('employment',{'organization':'Sample Studio'})
        work=self.w.list_evolution_work()['eligible'][0]['work_id']
        _,initial=self.e.store.read()
        self.assertEqual(initial['jobs'][work]['spec']['version'],3)
        legacy=copy.deepcopy(initial['jobs'][work]['spec'])
        legacy.update(version=1,instructions='Original pinned legacy instructions.')
        legacy.pop('context_format',None)
        migration_schema=legacy['output_schema']['properties']['contract']['properties']['migrations']['additionalProperties']
        migration_schema['properties'].pop('wrap_scalars_only',None)
        migration_schema.pop('dependentRequired',None)
        field_schema=legacy['output_schema']['properties']['contract']['properties']['predicates']['additionalProperties']['properties']['fields']
        field_schema['additionalProperties']={'enum':['string','number','boolean','entity']}
        def older_state(state,revision):
            state['evolution_format']=1;state['jobs'][work]['spec']=legacy
        self.e.store.transact('fixture-legacy-job',{},self.rev(),older_state)
        seen=[]
        def handler(context,**kwargs):
            seen.append(context['spec'])
            if context['type']=='domain-evaluate':return {'candidate_id':context['inputs']['candidate_id']}
            return {'contract':NEW,'rationale':'Legacy pinned job uses existing scalar-only contract grammar.'}
        report=evolution_worker.run(self.w,handler=handler,max_jobs=3,total_seconds=30,wall_clock=lambda:self.tick[0])
        self.assertEqual(report['submitted'],2)
        self.assertEqual(seen[0],legacy)
        _,after=self.e.store.read();self.assertEqual(after['evolution_format'],3)
        self.assertEqual(after['jobs'][work]['spec'],legacy)
        self.assertIn('awaiting_review',{c['status'] for c in self.e.discover_evolution()['candidates']})

    def test_worker_contract_schema_advertises_nullable_bounded_field_types(self):
        import jsonschema
        schema=self.e._result_schema('domain-draft')
        contract={'predicates':{'note':{'value_type':'object','cardinality':'many','temporal':False,
            'fields':{'owner':{'type':'string','nullable':True},
                      'labels':{'type':'array','items':'string','max_items':64}}}}}
        jsonschema.validate({'contract':contract,'rationale':'Preserve unknowns and list values.'},schema)
        bad=copy.deepcopy(contract);bad['predicates']['note']['fields']['labels'].pop('max_items')
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate({'contract':bad,'rationale':'Unbounded list'},schema)

    def test_legacy_job_cannot_submit_new_field_grammar_outside_pinned_version(self):
        self.boot();self.claim('employment',{'organization':'Sample Studio'})
        work=self.w.list_evolution_work()['eligible'][0]['work_id']
        def legacy_job(state,revision):
            spec=state['jobs'][work]['spec'];spec['version']=1
            spec['output_schema']['properties']['contract']['properties']['predicates']['additionalProperties']['properties']['fields']['additionalProperties']={'enum':['string','number','boolean','entity']}
        self.e.store.transact('fixture-legacy-descriptor',{},self.rev(),legacy_job)
        attempt=self.w.claim_evolution_work(self.op(),work)['result']['attempt']
        rich=copy.deepcopy(NEW);rich['predicates']['employment']['fields']['role']={'type':'string','nullable':True}
        revision=self.rev()
        with self.assertRaisesRegex(ValueError,'Pinned version 1'):
            self.w.submit_evolution_result(self.op(),work,attempt,{'contract':rich,'rationale':'New grammar outside pinned job'})
        self.assertEqual(self.rev(),revision)
        self.w.submit_evolution_result(self.op(),work,attempt,{'contract':NEW,'rationale':'Preserve original scalar-only grammar'})

    def test_completed_evaluation_reports_shape_failure_without_losing_claim(self):
        value={'assigned_owner':None,'labels':['reported','question']}
        claim=self.claim('case_record',value)
        incompatible={'predicates':{'case_record':{'value_type':'object','cardinality':'many','temporal':False}}}
        self.process({'contract':incompatible,'rationale':'Incorrectly assume omitted fields allow arbitrary keys.'})
        candidate=next(c['candidate_id'] for c in self.e.discover_evolution()['candidates'] if c['status']=='drafted')
        result=self.process({'candidate_id':candidate})['result']['validation']
        self.assertFalse(result['passed'])
        self.assertEqual(result['remaining_model_gap_reasons'],{'object_fields':1})
        with self.assertRaises(ValueError):
            self.e.review_domain_change(self.op(),candidate,True,'Cannot bypass failed shape validation',self.rev())
        stored=self.e.query_domain('people')['provisional']
        self.assertEqual(stored[0]['claim_id'],claim);self.assertEqual(stored[0]['value'],value)

    def test_actual_model_change_preserves_claims_and_rollback_later_writes(self):
        self.boot(); original = self.claim('employer', 'Example Labs')
        second = self.claim('employment', {'organization': 'Sample Studio', 'role': 'advisor'}, effective_from='2026-01-01')
        before = self.e.query_domain('people', predicate='employment'); self.assertEqual(before['matches'], [])
        candidate = self.candidate()
        self.e.review_domain_change(self.op(), candidate, True, 'reviewed evidence and held-out results', self.rev())
        self.assertEqual({m['claim_id'] for m in self.e.query_domain('people', predicate='employment')['matches']}, {original, second})
        later = self.claim('employment', {'organization': 'Third Example'}, effective_from='2026-06-01')
        self.e.rollback_domain(self.op(), 'people', 1, 'restore reviewed previous view', self.rev())
        view = self.e.query_domain('people')
        self.assertEqual({m['claim_id'] for m in view['matches']}, {original})
        self.assertIn(later, {m['claim_id'] for m in view['provisional']})

    def test_worker_cannot_promote_and_fake_evaluation_is_not_accepted(self):
        self.boot(); self.claim('employment', {'organization': 'Sample Studio'})
        self.process({'contract': NEW, 'rationale': 'dated roles'})
        candidate = self.e.discover_evolution()['candidates'][-1]['candidate_id']
        with self.assertRaises(PermissionError):
            self.w.review_domain_change(self.op(), candidate, True, 'approve', self.rev())
        with self.assertRaises(ValueError): self.process({'candidate_id': candidate, 'passed': True})
        with self.assertRaises(ValueError):
            self.e.review_domain_change(self.op(), candidate, True, 'approve', self.rev())

    def test_lease_handoff_fences_old_worker_and_reuses_checkpoint(self):
        self.boot(); self.claim('employment', {'organization': 'Sample Studio'})
        work = self.w.list_evolution_work()['eligible'][0]['work_id']
        a = self.w.claim_evolution_work(self.op(), work)['result']['attempt']
        self.w.checkpoint_evolution_work(self.op(), work, a, 'Checked source; contract drafting remains.')
        self.tick[0] += 301
        other = Evolution(self.root, writable=True, worker_id='worker-b', clock=lambda:self.tick[0])
        b = other.claim_evolution_work(self.op(), work)['result']['attempt']
        self.assertGreater(b, a)
        self.assertIn('drafting', other.get_evolution_work(work, b)['checkpoint'])
        with self.assertRaises(ValueError): self.w.submit_evolution_result(self.op(), work, a, {'contract':NEW,'rationale':'late'})

    def test_withdrawn_source_hides_claim_and_blocks_promotion(self):
        self.boot(); claim = self.claim('employment', {'organization': 'Sample Studio'})
        candidate = self.candidate()
        self.core.withdraw_input(operation_id='withdraw', source_id=self.source['source_id'],
                                 reason='remove fixture', expected_revision=self.core.discover()['revision'])
        with self.assertRaises(ValueError):
            self.e.review_domain_change(self.op(), candidate, True, 'stale', self.rev())
        view = self.e.query_domain('people')
        self.assertFalse(view['matches'])
        self.assertNotIn('Sample Studio', str(view))
        self.assertIn(claim, {x['claim_id'] for x in view['gaps']})

    def test_correction_rests_on_the_users_words_and_survives_original_source_withdrawal(self):
        self.boot(); claim=self.claim('employer','Example Labs')
        approval=owner_word(self.core)
        self.e.correct_claim(self.op(),claim,'Corrected Organization','User clarified their own role',self.rev(),**approval)
        self.core.withdraw_input(operation_id='withdraw',source_id=self.source['source_id'],reason='withdraw old source',
                                 expected_revision=self.core.discover()['revision'])
        value=self.e.query_domain('people')['matches'][0]
        self.assertEqual(value['value'],'Corrected Organization')
        # The replaced value's source stays listed as history; only the user's words support the value now.
        self.assertEqual(value['sources'],[self.source,*approval['approval_sources']])
        self.assertEqual([e['source_id'] for e in value['evidence']],[approval['approval_sources'][0]['source_id']])
        self.assertEqual(value['original_authors'],['Fictional owner','Fixture source'])
        self.assertEqual((value['approval'],value['approved_by']),('explicit',approval['approved_by']))
        self.assertTrue(value['protected'])

    def test_invalid_locator_and_reserved_domains_are_rejected(self):
        self.boot()
        for locator in ('line 999','lines 1-999','invented section'):
            source={**self.source,'locator':locator}
            with self.assertRaises(ValueError):
                self.e.capture_claim(self.op(),'people','Rowan','employer','Example Labs',[source],self.rev())
        with self.assertRaises(ValueError):self.e.bootstrap_domain(self.op(),'tasks',OLD,'shadow legacy',self.rev())
        with self.assertRaises(ValueError):self.e.capture_claim(self.op(),'inventory','cup','employer','x',[self.source],self.rev())

    def test_new_evidence_supersedes_pending_jobs_and_claims_keep_stable_ids(self):
        self.boot(); first=self.claim('employment',{'organization':'Sample Studio'})
        old=self.e.discover_evolution()['candidates'][0]
        self.claim('employment',{'organization':'Another Example'})
        current=self.e.discover_evolution()['candidates']
        self.assertEqual(next(c for c in current if c['candidate_id']==old['candidate_id'])['status'],'superseded')
        jobs=self.w.list_evolution_work()['eligible'];self.assertEqual(len(jobs),1)
        self.assertNotEqual(jobs[0]['work_id'],old['work_id'])
        self.e.correct_claim(self.op(),first,{'organization':'Corrected Example'},'user correction',self.rev(),**owner_word(self.core))
        _,state=self.e.store.read();self.assertEqual(len(state['claims'][first]['versions']),2)

    def test_atomic_source_guard_rejects_withdrawal_between_validation_and_publish(self):
        self.boot();self.claim('employment',{'organization':'Sample Studio'});candidate=self.candidate()
        original=self.e.store._git;injected=[False]
        def race(*args,**kwargs):
            if args==('update-ref','--stdin') and not injected[0]:
                injected[0]=True
                self.core.withdraw_input(operation_id='concurrent-withdraw',source_id=self.source['source_id'],
                    reason='withdraw during review',expected_revision=self.core.store.read()[0])
            return original(*args,**kwargs)
        with patch.object(self.e.store,'_git',side_effect=race):
            with self.assertRaises(Conflict):
                self.e.review_domain_change(self.op(),candidate,True,'reviewed',self.rev())
        self.assertEqual(self.e.discover_evolution()['contracts']['people']['version'],1)

    def test_entity_links_are_real_and_preserved_by_projection_and_rollback(self):
        person=self.core.capture_entity(operation_id='person',label='Rowan',kind='person',sources=[self.source['source_id']],
            expected_revision=self.core.store.read()[0])['result']['entity_id']
        org=self.core.capture_entity(operation_id='org',label='Example Organization',kind='organization',sources=[self.source['source_id']],
            expected_revision=self.core.store.read()[0])['result']['entity_id']
        old={'predicates':{'employer':{'value_type':'entity','cardinality':'one','temporal':False}}}
        new={'predicates':{'employment':{'value_type':'object','fields':{'organization':'entity'},'required':['organization'],
            'cardinality':'many','temporal':True}},'migrations':{'employer':{'predicate':'employment','wrap':'organization'}}}
        self.e.bootstrap_domain(self.op(),'people',old,'reviewed',self.rev())
        with self.assertRaises(ValueError):self.claim('employer','ent-invented')
        claim=self.e.capture_claim(self.op(),'people',person,'employer',org,[self.source],self.rev())['result']['claim_id']
        self.e.capture_claim(self.op(),'people',person,'employment',{'organization':org},[self.source],self.rev(),effective_from='2026-01-01')
        self.process({'contract':new,'rationale':'dated relationship'})
        candidate=[c for c in self.e.discover_evolution()['candidates'] if c['status']=='drafted'][0]['candidate_id']
        self.process({'candidate_id':candidate});self.e.review_domain_change(self.op(),candidate,True,'reviewed',self.rev())
        projected=next(x for x in self.e.query_domain('people')['matches'] if x['claim_id']==claim)
        self.assertEqual(projected['value'],{'organization':org});self.assertEqual(projected['subject'],person)
        self.e.rollback_domain(self.op(),'people',1,'restore',self.rev())
        original=next(x for x in self.e.query_domain('people')['matches'] if x['claim_id']==claim)
        self.assertEqual(original['value'],org)

    def test_bootstrap_cannot_bypass_review_of_existing_provisional_claims(self):
        self.claim('employer','Example Labs')
        with self.assertRaises(ValueError):self.boot()

    def test_capture_retry_has_one_claim_and_nomination(self):
        self.boot();rev=self.rev()
        args=('stable-op','people','Rowan','employment',{'organization':'Sample Studio'},[self.source],rev)
        first=self.e.capture_claim(*args);second=self.e.capture_claim(*args)
        self.assertEqual(first,second)
        _,state=self.e.store.read();self.assertEqual(len(state['claims']),1);self.assertEqual(len(state['candidates']),1)

    def test_withdrawal_hides_candidate_rationale_and_promoted_review_details(self):
        self.boot();self.claim('employment',{'organization':'Sample Studio'})
        self.process({'contract':NEW,'rationale':'Sample Studio is a concurrent role.'})
        candidate=self.e.discover_evolution()['candidates'][0]['candidate_id']
        self.process({'candidate_id':candidate})
        self.e.review_domain_change(self.op(),candidate,True,'Reviewed Sample Studio evidence',self.rev())
        self.core.withdraw_input(operation_id='withdraw',source_id=self.source['source_id'],reason='withdraw source',
                                 expected_revision=self.core.store.read()[0])
        discovery=self.e.discover_evolution();view=self.e.query_domain('people')
        self.assertNotIn('Sample Studio',str(discovery));self.assertNotIn('Sample Studio',str(view))
        self.assertTrue(discovery['contracts']['people']['details_withheld'])

    def test_lossy_contract_is_rejected_despite_worker_success_claims(self):
        self.boot();old=self.claim('employer','Example Labs');self.claim('employment',{'organization':'Sample Studio'})
        lossy={'predicates':NEW['predicates']}
        self.process({'contract':lossy,'rationale':'This would forget the old employer.'})
        candidate=[c for c in self.e.discover_evolution()['candidates'] if c['status']=='drafted'][0]['candidate_id']
        result=self.process({'candidate_id':candidate})['result']
        self.assertFalse(result['validation']['passed']);self.assertIn(old,result['validation']['lost_claim_ids'])
        with self.assertRaises(ValueError):self.e.review_domain_change(self.op(),candidate,True,'unsafe',self.rev())
        self.e.review_domain_change(self.op(),candidate,False,'reject information loss',self.rev())
        self.assertEqual(self.e.discover_evolution()['contracts']['people']['version'],1)

    def test_new_source_claim_cannot_displace_protected_correction(self):
        self.boot();claim=self.claim('employer','Example Labs')
        self.e.correct_claim(self.op(),claim,'User Correction','explicit correction',self.rev(),**owner_word(self.core))
        conflicting=self.claim('employer','Example Labs')
        view=self.e.query_domain('people')
        self.assertEqual([x['claim_id'] for x in view['matches']],[claim])
        self.assertEqual([x['claim_id'] for x in view['provisional']],[conflicting])

    def test_repeated_extraction_assignment_does_not_duplicate_claims(self):
        self.boot()
        job=self.e.enqueue_evolution_work(self.op(),'claim-extract','people',[self.source],self.rev())['result']['work_id']
        attempt=self.w.claim_evolution_work(self.op(),job)['result']['attempt']
        self.w.submit_evolution_result(self.op(),job,attempt,{'claims':[{'subject':'Rowan','predicate':'employer',
            'value':'Example Labs','sources':[self.source]}]})
        replay=self.e.enqueue_evolution_work(self.op(),'claim-extract','people',[self.source],self.rev())['result']
        self.assertEqual(replay['work_id'],job)
        self.assertEqual(replay['status'],'complete')
        self.assertEqual(len(self.e.query_domain('people')['matches']),1)

    def test_exact_claim_queries_do_not_fuzzily_return_other_claims(self):
        self.boot();claim=self.claim('employer','Example Labs')
        self.claim('employment',{'organization':'Sample Studio'})
        query=self.e.query_domain('people',query=claim)
        self.assertEqual([x['claim_id'] for x in query['matches']+query['provisional']],[claim])
        unknown=self.e.query_domain('people',query='cl-0123456789abcdef01234567')
        self.assertEqual(unknown['matches']+unknown['provisional'],[])

    def test_extraction_refines_locator_without_expanding_authorized_evidence(self):
        self.boot()
        captured=self.core.capture_input(operation_id='multiline',title='Bounded evidence',input_type='observation',
            content='Unassigned context.\nRowan works at Example Labs.\nRowan advises Sample Studio.\nUnassigned footer.',
            author='Fixture publisher',captured='2026-12-03',coverage='full',tags=['fixture'],
            expected_revision=self.core.store.read()[0])
        assigned={'source_id':captured['result']['source_id'],'revision':captured['revision'],'locator':'lines 2-3'}
        job=self.e.enqueue_evolution_work(self.op(),'claim-extract','people',[assigned],self.rev())['result']['work_id']
        attempt=self.w.claim_evolution_work(self.op(),job)['result']['attempt']
        def result(source):
            return {'claims':[{'subject':'Rowan','predicate':'employer','value':'Example Labs','sources':[source]}]}
        for bad in ({**assigned,'locator':'lines 1-3'}, {**assigned,'locator':'lines 2-4'},
                    {**assigned,'locator':'line 4'}, {**assigned,'revision':self.source['revision']},
                    self.source, {**assigned,'locator':'not a locator'}):
            with self.assertRaises(ValueError):self.w.submit_evolution_result(self.op(),job,attempt,result(bad))
        refined={**assigned,'locator':'line 2'}
        self.w.submit_evolution_result(self.op(),job,attempt,result(refined))
        claim=self.e.query_domain('people')['matches'][0]
        self.assertEqual(claim['sources'],[refined])
        self.assertEqual(claim['original_authors'],['Fixture publisher'])
        self.assertEqual(claim['value'],'Example Labs')

    def test_extraction_assignment_exposes_actual_identifier_and_source_constraints(self):
        schema=self.e._result_schema('claim-extract')['properties']['claims']['items']['properties']
        self.assertEqual(schema['predicate']['maxLength'],64)
        self.assertEqual(schema['predicate']['pattern'],'^[a-z][a-z0-9_-]{0,63}$')
        self.assertIn('narrower',schema['sources']['items']['description'])
        self.assertIn('authorship',schema['value']['description'])

    def test_lightweight_registry_does_not_load_claim_sources_or_contract_details(self):
        self.boot();self.claim('employment',{'organization':'Sample Studio'})
        with patch.object(self.e,'_sources',side_effect=AssertionError('Registry must not fetch evidence')):
            registry=self.e.discover_evolution(include_details=False)
        self.assertEqual(registry['domains'],['people'])
        self.assertEqual(registry['contracts'],{})
        self.assertEqual(registry['candidates'],[])
        self.assertFalse(registry['details_included'])

    def queue_extractions(self, count, claims=0):
        """Jobs that each extract from their own input, in a domain whose claims cite inputs of their own."""
        def cite(name):
            r = self.core.capture_input(operation_id=self.op(), title=f'Fictional note {name}', input_type='observation',
                content=f'Person {name} works at Example Labs.', author='Fixture source', captured='2026-12-03',
                coverage='full', tags=['fixture'], expected_revision=self.core.discover()['revision'])
            return {'source_id': r['result']['source_id'], 'revision': r['revision'], 'locator': 'line 1'}
        for i in range(claims):
            self.e.capture_claim(self.op(), 'people', f'Person c{self.n}', 'employer', 'Example Labs', [cite(f'c{self.n}')], self.rev())
        return [self.e.enqueue_evolution_work(self.op(), 'claim-extract', 'people', [cite(f'j{i}')], self.rev())['result']['work_id']
                for i in range(count)]

    def extract(self, context, *, timeout):
        """A model step that returns a valid fictional result."""
        self.assertIsNone(read_session.CURRENT.get())  # It must never hold a read snapshot open.
        return {'claims': [{'subject': 'Person ' + context['work_id'], 'predicate': 'employer', 'value': 'Example Labs',
                            'sources': context['inputs']['sources']}]}

    def run_worker(self, engine, handler, **options):
        return evolution_worker.run(engine, handler, wall_clock=lambda: self.tick[0], **options)

    def test_worker_run_loads_the_workspace_a_fixed_number_of_times_however_many_claims_a_job_carries(self):
        self.boot()
        work = self.queue_extractions(2, claims=2)
        store = type(self.w.core_store)
        def loads():
            calls, original = [], store._load_uncached
            def counted(this): calls.append(1); return original(this)
            # Each read loads for itself: what a process keeps between reads (PRs 109 and 118) would change the count.
            with patch.dict('os.environ', GIZMO_SNAPSHOT_CACHE_MB='0'), patch.object(store, '_load_uncached', counted):
                report = self.run_worker(self.w, self.extract, max_jobs=1)
            self.assertEqual(report['submitted'], 1, report)
            return len(calls)
        few = loads()
        self.queue_extractions(0, claims=6)
        self.assertEqual(loads(), few)
        self.assertEqual({self.w.store.read()[1]['jobs'][w]['status'] for w in work}, {'complete'})

    def test_worker_run_hands_the_model_step_what_a_plain_read_returns(self):
        self.boot(); self.queue_extractions(1, claims=3); self.claim('employment', {'organization': 'Sample Studio'})
        seen = []
        def check(context, *, timeout):
            plain = self.w.get_evolution_work(context['work_id'], 1)
            self.assertIsNotNone(plain.pop('checkpoint'))  # Written after the worker's own read.
            self.assertIsNone(context['checkpoint'])
            self.assertEqual({k: v for k, v in context.items() if k != 'checkpoint'}, plain)
            seen.append(context['type'])
            raise evolution_worker.AgentError('capacity')
        report = self.run_worker(self.w, check, max_jobs=2)
        self.assertEqual((sorted(seen), report['blocked']), (['claim-extract', 'domain-draft'], 2))

    def test_worker_killed_mid_job_keeps_its_lease_until_expiry_then_another_worker_finishes_it(self):
        self.boot(); work, = self.queue_extractions(1)
        class Killed(BaseException): pass
        def die(context, *, timeout): raise Killed
        with self.assertRaises(Killed): self.run_worker(self.w, die)
        self.assertIsNone(read_session.CURRENT.get())
        other = Evolution(self.root, writable=True, worker_id='worker-b', clock=lambda: self.tick[0])
        self.assertEqual(self.run_worker(other, self.extract)['stop_reason'], 'idle')
        self.tick[0] += 301
        self.assertEqual(self.run_worker(other, self.extract)['submitted'], 1)
        with self.assertRaisesRegex(ValueError, 'lease expired'):
            self.w.submit_evolution_result(self.op(), work, 1, {'claims': [{'subject': 'Late', 'predicate': 'employer',
                                                                          'value': 'Example Labs', 'sources': [self.source]}]})
        job = self.e.store.read()[1]['jobs'][work]
        self.assertEqual((job['status'], job['attempt'], job['worker']), ('complete', 2, 'worker-b'))

    def test_worker_whose_lease_expires_during_the_model_step_saves_nothing(self):
        self.boot(); work, = self.queue_extractions(1)
        def slow(context, *, timeout):
            self.tick[0] += 301
            return self.extract(context, timeout=timeout)
        report = self.run_worker(self.w, slow, max_jobs=1)
        self.assertEqual((report['submitted'], report['rejected']), (0, 1))
        state = self.e.store.read()[1]
        self.assertEqual((state.get('claims', {}), state['jobs'][work]['attempt']), ({}, 1))
        self.assertEqual(self.run_worker(self.w, self.extract, max_jobs=1)['submitted'], 1)

    def test_worker_run_sees_what_another_worker_changed_between_its_two_reads(self):
        self.boot(); first, second = self.queue_extractions(2)
        other = Evolution(self.root, writable=True, worker_id='worker-b', clock=lambda: self.tick[0])
        taken = self.w.list_evolution_work()['eligible'][0]['work_id']
        claimed, steps, seen = self.w.claim_evolution_work, [], []
        def claim_then_change(operation_id, work_id):
            if not steps:
                steps.append('taken'); other.claim_evolution_work('other-claim', taken)
            result = claimed(operation_id, work_id)
            if 'saved' not in steps:
                steps.append('saved')
                other.submit_evolution_result('other-submit', taken, 1, {'claims': [{'subject': 'Person other', 'predicate': 'employer',
                    'value': 'Example Labs', 'sources': self.e.store.read()[1]['jobs'][taken]['inputs']['sources']}]})
            return result
        def handler(context, *, timeout):
            seen.append((context['work_id'], [claim['subject'] for claim in context['inputs']['claims']]))
            return self.extract(context, timeout=timeout)
        with patch.object(self.w, 'claim_evolution_work', claim_then_change):
            report = self.run_worker(self.w, handler)
        left = second if taken == first else first
        self.assertEqual([(row['work_id'], row['status'], row.get('error')) for row in report['jobs']],
                         [(taken, 'rejected', 'claim_unavailable'), (left, 'submitted', None)])
        self.assertEqual(seen, [(left, ['Person other'])])  # Each read opens its own view of the queue.

    def test_two_workers_at_once_never_both_finish_a_job(self):
        self.boot(); work = self.queue_extractions(4)
        other = Evolution(self.root, writable=True, worker_id='worker-b', clock=lambda: self.tick[0])
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            reports = list(pool.map(lambda engine: self.run_worker(engine, self.extract, max_jobs=8), (self.w, other)))
        done = [row['work_id'] for report in reports for row in report['jobs'] if row['status'] == 'submitted']
        self.assertEqual(len(done), len(set(done)))
        state = self.e.store.read()[1]
        self.assertEqual({w for w in work if state['jobs'][w]['status'] == 'complete'}, set(done))
        self.assertEqual(len(state.get('claims', {})), len(done))  # One claim per finished job, none from a lost one.
        # How many finish depends on timing: a save by one worker gets the other's result refused, sometimes every time.


if __name__ == '__main__': unittest.main()
