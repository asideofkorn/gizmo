"""Fictional source-grounded repair, review fences and worker-skill delivery."""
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

from core import Core
from evolution import Evolution
from test_evolution import owner_word
import gateway
import worker_skills
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);(self.root/'.gizmo-workspace').touch()
        for args in (('init','-q'),('add','.'),('-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','seed')):
            subprocess.run(['git','-C',str(self.root),*args],check=True,capture_output=True)
        self.core=Core(self.root,writable=True)
        saved=self.core.capture_input('input','Fictional source','observation',
            'Casey was an engineer at North Labs.\nCasey is a researcher at South Labs starting 2026-01-01.\nA different Casey is a recruiter.\n',
            'full','Fictional author','2026-12-04',['fixture'],self.core.discover()['revision'])
        self.source={'source_id':saved['result']['source_id'],'revision':saved['revision'],'locator':'line 1'}
        self.bounds={**self.source,'locator':'lines 1-3'}
        self.tick=[100.0]
        self.owner=Evolution(self.root,writable=True,can_execute=True,clock=lambda:self.tick[0])
        self.worker=Evolution(self.root,writable=True,worker_id='proposer',clock=lambda:self.tick[0])
        self.reviewer=Evolution(self.root,writable=True,worker_id='reviewer',repair_reviewer=True,clock=lambda:self.tick[0])
        self.claim=self.owner.capture_claim('claim','people','Wrong attribution','role','designer',[self.source],self.rev())['result']['claim_id']
        self.n=0

    def op(self):self.n+=1;return f'op-{self.n}'
    def rev(self):return self.owner.discover_evolution()['revision']
    def request(self):
        return self.owner.request_claim_repair(self.op(),self.claim,'Incorrect attribution, role and citation.',self.rev(),[self.bounds])['result']
    def lease(self,engine,work_id):return engine.claim_evolution_work(self.op(),work_id)['result']['attempt']
    def propose(self,case,action='replace'):
        self.attempt=self.lease(self.worker,case['work_id'])
        output={'action':action,'reason':'Original source line 2 supports this attribution and role.',
                'replacement':{'subject':'Casey','predicate':'employment',
                    'value':{'organization':'South Labs','role':'researcher'},
                    'sources':[{**self.source,'locator':'line 2'}],'effective_from':'2026-01-01'} if action=='replace' else None}
        result=self.worker.submit_evolution_result(self.op(),case['work_id'],self.attempt,output)['result']
        return result,output
    def review(self,proposal,decision='approve'):
        work_id=proposal['next_work_id'];attempt=self.lease(self.reviewer,work_id)
        args=dict(operation_id=self.op(),work_id=work_id,attempt=attempt,result={
            'decision':decision,'reason':'Independent fictional evidence inspection.',
            'evidence':[{**self.source,'locator':'line 2'}] if decision=='approve' else []})
        return self.reviewer.submit_evolution_result(**args),args
    def latest(self):
        _,state=self.owner.store.read();return self.owner._latest(state['claims'][self.claim])

    def test_repair_replaces_attribution_predicate_citation_and_dates_with_history(self):
        case=self.request();proposal,_=self.propose(case)
        self.assertEqual(self.latest()['value'],'designer')
        accepted,args=self.review(proposal)
        self.assertEqual(accepted['result']['disposition'],'applied')
        latest=self.latest()
        self.assertEqual((latest['subject'],latest['predicate']),('Casey','employment'))
        self.assertEqual(latest['value']['role'],'researcher')
        self.assertEqual(latest['effective_from'],'2026-01-01')
        self.assertEqual(latest['original_authors'],['Fictional author'])
        self.assertEqual(latest['contributor'],'proposer');self.assertFalse(latest['protected'])
        self.assertEqual(latest['capture_method'],'reviewed_repair')
        self.assertEqual(latest['review']['worker_id'],'reviewer')
        self.assertEqual(latest['sources'][0]['locator'],'line 2')
        _,state=self.owner.store.read()
        self.assertEqual(state['claims'][self.claim]['versions'][0]['value'],'designer')
        self.assertEqual(state['evolution_format'],4)
        self.assertTrue(any(c['status']=='nominated' for c in state['candidates'].values()))
        self.assertEqual(self.reviewer.submit_evolution_result(**args),accepted)  # lost acknowledgement
        self.assertEqual(len(self.owner.store.read()[1]['claims'][self.claim]['versions']),2)
        reader=Evolution(self.root)
        rows=reader.query_domain('people',subject='Casey')['provisional']
        self.assertEqual(rows[0]['claim_id'],self.claim)
        self.assertEqual(reader.query_domain('people',subject='Wrong attribution')['provisional'],[])

    def test_proposer_and_ordinary_worker_cannot_review_or_promote(self):
        case=self.request();proposal,_=self.propose(case);work_id=proposal['next_work_id']
        self.assertNotIn(work_id,[x['work_id'] for x in self.worker.list_evolution_work()['eligible']])
        with self.assertRaises(ValueError):self.lease(self.worker,work_id)
        same=Evolution(self.root,writable=True,worker_id='proposer',repair_reviewer=True)
        with self.assertRaisesRegex(ValueError,'own repair'):self.lease(same,work_id)
        self.assertTrue(all(x['type']=='repair-review' for x in self.reviewer.list_evolution_work()['eligible']))
        with self.assertRaises(PermissionError):self.reviewer.correct_claim(self.op(),self.claim,'unsafe','not authorized',self.rev())
        with self.assertRaises(PermissionError):self.worker.request_claim_repair(self.op(),self.claim,'self assignment',self.rev())

    def test_normal_worker_cannot_submit_using_reviewer_identity_without_capability(self):
        proposal,_=self.propose(self.request());work_id=proposal['next_work_id']
        attempt=self.lease(self.reviewer,work_id)
        impostor=Evolution(self.root,writable=True,worker_id='reviewer',clock=lambda:self.tick[0])
        with self.assertRaises(PermissionError):impostor.submit_evolution_result(self.op(),work_id,attempt,
            {'decision':'approve','reason':'wrong role','evidence':[self.bounds]})
        self.assertEqual(self.latest()['version'],1)

    def test_duplicate_requests_do_not_create_duplicate_work(self):
        first=self.request();second=self.request();self.assertEqual(first,second)
        self.assertEqual(len(self.owner.list_claim_repairs()['repairs']),1)

    def test_reviewer_can_agree_rejection_was_mistaken(self):
        proposal,_=self.propose(self.request(),'no_change');accepted,_=self.review(proposal)
        self.assertEqual(accepted['result']['disposition'],'no_change');self.assertEqual(self.latest()['version'],1)

    def test_blocked_work_can_be_explicitly_requeued_with_same_pins(self):
        case=self.request();attempt=self.lease(self.worker,case['work_id'])
        self.worker.submit_evolution_result(self.op(),case['work_id'],attempt,
            {'action':'blocked','reason':'Fixture interrupted before reasoning.','replacement':None})
        self.assertEqual(self.owner.list_claim_repairs()['repairs'][0]['status'],'blocked')
        self.owner.requeue_evolution_work(self.op(),case['work_id'],self.rev())
        proposal,_=self.propose(case);self.review(proposal)
        self.assertEqual(self.latest()['value']['role'],'researcher')

    def test_retry_feedback_is_durable_and_rounds_are_bounded(self):
        case=self.request()
        for round_number in (1,2):
            proposal,_=self.propose(case);accepted,_=self.review(proposal,'reject')
            case=self.owner.list_claim_repairs()['repairs'][0]
            self.assertEqual(case['status'],'pending' if round_number==1 else 'exhausted')
        self.assertEqual(self.latest()['version'],1)
        self.assertEqual(self.request()['status'],'exhausted')
        _,state=self.owner.store.read();self.assertEqual(len(state['repairs'][case['repair_id']]['history']),2)

    def test_source_and_version_changes_prevent_application_and_withhold_context(self):
        proposal,_=self.propose(self.request())
        self.owner.correct_claim(self.op(),self.claim,'explicit user value','User correction',self.rev(),**owner_word(self.core))
        attempt=self.lease(self.reviewer,proposal['next_work_id'])
        ctx=self.reviewer.get_evolution_work(proposal['next_work_id'],attempt)
        self.assertNotIn('claim',ctx['inputs']);self.assertNotIn('proposal',ctx['inputs'])
        with self.assertRaises(ValueError):self.reviewer.submit_evolution_result(self.op(),proposal['next_work_id'],attempt,
            {'decision':'approve','reason':'stale','evidence':[self.bounds]})
        self.assertTrue(self.latest()['protected']);self.assertEqual(self.latest()['value'],'explicit user value')
        with self.assertRaisesRegex(ValueError,'user approved'):self.request()

    def test_unavailable_source_blocks_without_exposing_retained_proposal(self):
        proposal,_=self.propose(self.request());attempt=self.lease(self.reviewer,proposal['next_work_id'])
        original=self.reviewer._sources
        def unavailable(sources,include_content=False):
            return [{**row,'availability':'withdrawn'} for row in original(sources,include_content=False)]
        with patch.object(self.reviewer,'_sources',unavailable):
            ctx=self.reviewer.get_evolution_work(proposal['next_work_id'],attempt)
            self.assertNotIn('proposal',ctx['inputs']);self.assertNotIn('source_evidence',ctx['inputs'])
            result=self.reviewer.submit_evolution_result(self.op(),proposal['next_work_id'],attempt,
                {'decision':'blocked','reason':'Original source unavailable.','evidence':[]})
        self.assertEqual(result['result']['disposition'],'blocked');self.assertEqual(self.latest()['version'],1)

    def test_changed_replacement_entity_binding_invalidates_review(self):
        proposal,_=self.propose(self.request());attempt=self.lease(self.reviewer,proposal['next_work_id'])
        original=self.reviewer._entity_status
        with patch.object(self.reviewer,'_entity_status',side_effect=lambda c: {'changed':{'canonical':'other'}} if c['subject']=='Casey' else original(c)):
            ctx=self.reviewer.get_evolution_work(proposal['next_work_id'],attempt)
            self.assertNotIn('proposal',ctx['inputs'])
            with self.assertRaises(ValueError):self.reviewer.submit_evolution_result(self.op(),proposal['next_work_id'],attempt,
                {'decision':'approve','reason':'stale identity','evidence':[self.bounds]})
        self.assertEqual(self.latest()['version'],1)

    def test_proposal_cannot_expand_sources_or_create_unknown_entity(self):
        case=self.request();attempt=self.lease(self.worker,case['work_id'])
        for change in ({'sources':[{**self.source,'locator':'line 4'}]}, {'subject':'ent-unknown'},
                       {'effective_from':'2026-02-30'}, {'protected':True}):
            replacement={'subject':'Casey','predicate':'role','value':'researcher','sources':[self.source],**change}
            with self.subTest(change=change),self.assertRaises((ValueError,__import__('jsonschema').ValidationError)):
                self.worker.submit_evolution_result(self.op(),case['work_id'],attempt,
                    {'action':'replace','reason':'test','replacement':replacement})
        self.assertEqual(self.latest()['version'],1)

    def test_review_must_cite_replacement_span_and_expired_lease_cannot_apply(self):
        proposal,_=self.propose(self.request());work_id=proposal['next_work_id'];attempt=self.lease(self.reviewer,work_id)
        with self.assertRaises(ValueError):self.reviewer.submit_evolution_result(self.op(),work_id,attempt,
            {'decision':'approve','reason':'Unrelated citation','evidence':[self.source]})
        self.tick[0]+=301
        with self.assertRaises(ValueError):self.reviewer.submit_evolution_result(self.op(),work_id,attempt,
            {'decision':'approve','reason':'Too late','evidence':[self.bounds]})
        self.assertEqual(self.latest()['version'],1)

    def test_source_withdrawal_at_publication_prevents_partial_application(self):
        proposal,_=self.propose(self.request());work_id=proposal['next_work_id'];attempt=self.lease(self.reviewer,work_id)
        original=self.reviewer.store._git;fired=[]
        def race(*args,**kwargs):
            if args==('update-ref','--stdin') and not fired:
                fired.append(True)
                self.core.withdraw_input('withdraw',self.source['source_id'],'Fixture withdrawal',self.core.discover()['revision'])
            return original(*args,**kwargs)
        with patch.object(self.reviewer.store,'_git',side_effect=race),self.assertRaises(ValueError):
            self.reviewer.submit_evolution_result(self.op(),work_id,attempt,
                {'decision':'approve','reason':'Source changed at publication','evidence':[self.bounds]})
        self.assertTrue(fired);self.assertEqual(self.latest()['version'],1)
        self.assertEqual(self.owner.list_claim_repairs()['repairs'][0]['status'],'awaiting_review')

    def test_rollback_preserves_history_and_refuses_later_writes(self):
        case=self.request();proposal,_=self.propose(case);self.review(proposal)
        self.owner.rollback_claim_repair(self.op(),case['repair_id'],'Fixture rollback',self.rev())
        self.assertEqual(self.latest()['value'],'designer');self.assertEqual(self.latest()['subject'],'Wrong attribution')
        self.assertEqual(self.latest()['version'],3)
        # New repair, then a human correction: rollback must not erase the latter.
        case=self.request();proposal,_=self.propose(case);self.review(proposal)
        self.owner.correct_claim(self.op(),self.claim,'User final value','Explicit correction',self.rev(),**owner_word(self.core))
        with self.assertRaises(ValueError):self.owner.rollback_claim_repair(self.op(),case['repair_id'],'unsafe rollback',self.rev())
        self.assertEqual(self.latest()['value'],'User final value')

    def test_contradicted_reconciliation_automatically_queues_repair(self):
        work=self.owner.enqueue_evolution_work(self.op(),'claim-reconcile','people',[self.bounds],self.rev(),[self.claim])['result']['work_id']
        attempt=self.lease(self.worker,work)
        result=self.worker.submit_evolution_result(self.op(),work,attempt,
            {'claim_ids':[self.claim],'disposition':'contradicted','rationale':'Role and attribution conflict with original lines.'})
        self.assertEqual(len(result['result']['repairs']),1)
        self.assertEqual(self.latest()['version'],1)

    def test_domain_rejection_routes_only_explicit_faulty_claims(self):
        work=next(x['work_id'] for x in self.worker.list_evolution_work()['eligible'] if x['type']=='domain-draft')
        attempt=self.lease(self.worker,work)
        drafted=self.worker.submit_evolution_result(self.op(),work,attempt,{'contract':{'predicates':{
            'role':{'value_type':'string','cardinality':'many','temporal':False}}},'rationale':'Fixture'})['result']
        attempt=self.lease(self.worker,drafted['next_work_id'])
        self.worker.submit_evolution_result(self.op(),drafted['next_work_id'],attempt,{'candidate_id':drafted['candidate_id']})
        out=self.owner.review_domain_change(self.op(),drafted['candidate_id'],False,'Incorrect interpreted role',self.rev(),[self.claim])
        self.assertEqual(len(out['result']['repairs']),1)

    def test_skill_available_on_worker_mcp_and_pinned_into_jobs(self):
        server=gateway.build_server(self.root,False,False,evolution_worker_id='worker')
        tools={t.name for t in asyncio.run(server.list_tools())}
        self.assertIn('get_evolution_worker_skill',tools);self.assertNotIn('review_domain_change',tools)
        skill=self.worker.get_evolution_worker_skill()
        self.assertEqual(hashlib.sha256(skill['content'].encode()).hexdigest(),skill['sha256'])
        case=self.request();attempt=self.lease(self.worker,case['work_id'])
        ctx=self.worker.get_evolution_work(case['work_id'],attempt)
        self.assertEqual(ctx['spec']['worker_skill'],skill)
        with self.assertRaises(ValueError):self.worker.get_evolution_worker_skill('0'*64)
        with patch.object(worker_skills,'get_skill',return_value={'content':'changed'}):
            self.assertEqual(self.worker.get_evolution_work(case['work_id'],attempt)['spec']['worker_skill'],skill)
        with self.assertRaises(ValueError):worker_skills.pinned({**skill,'content':'tampered'})

    def test_fresh_stdio_reviewer_retrieves_skill_and_applies_scoped_repair(self):
        proposal,_=self.propose(self.request())
        async def exercise():
            params=StdioServerParameters(command=sys.executable,args=[str(Path(gateway.__file__)),
                '--workspace',str(self.root),'--evolution-worker-id','fresh-reviewer','--repair-reviewer','serve'])
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                async def call(name,**args):
                    result=await client.call_tool(name,args)
                    self.assertFalse(result.isError,result.content);return result.structuredContent
                skill=await call('get_evolution_worker_skill')
                self.assertEqual(skill['sha256'],worker_skills.get_skill()['sha256'])
                offered=await call('list_evolution_work')
                self.assertTrue(all(j['type']=='repair-review' for j in offered['eligible']))
                work_id=proposal['next_work_id']
                attempt=(await call('claim_evolution_work',operation_id='mcp-lease',work_id=work_id))['result']['attempt']
                context=await call('get_evolution_work',work_id=work_id,attempt=attempt)
                self.assertIn('researcher',context['inputs']['source_evidence'][0]['content'])
                applied=await call('submit_evolution_result',operation_id='mcp-review',work_id=work_id,attempt=attempt,
                    result={'decision':'approve','reason':'Fictional original-source check','evidence':[self.bounds]})
                self.assertEqual(applied['result']['disposition'],'applied')
                denied=await client.call_tool('review_domain_change',{})
                self.assertTrue(denied.isError)
        asyncio.run(exercise())
        self.assertEqual(self.latest()['review']['worker_id'],'fresh-reviewer')


if __name__=='__main__':unittest.main()
