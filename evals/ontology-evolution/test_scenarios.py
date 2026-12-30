"""Independent generic qualification of two fixture domains through public APIs."""
import copy
import importlib.util
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest

HERE = Path(__file__).resolve().parent
RUNTIME = HERE.parents[1] / 'services/gizmo-core'
sys.path.insert(0, str(RUNTIME))
from core import Core
from evolution import Evolution
import evolution_worker
from test_evolution import owner_word

spec = importlib.util.spec_from_file_location('ontology_scenarios', HERE / 'scenario.py')
scenario = importlib.util.module_from_spec(spec); spec.loader.exec_module(scenario)
CASES = json.loads((HERE / 'fixtures.json').read_text())['cases']


def proposed(case):
    """Explicit operator fixture candidate; native trials never receive this helper."""
    if case['domain'] == 'people':
        old, new, wrap = 'employer', 'employment', 'organization'
        fields = {'organization': 'string', 'role': 'string'}
    else:
        old, new, wrap = 'inspection', 'inspections', 'result'
        fields = {'result': 'string', 'inspector': 'string', 'location': 'string'}
    return {'predicates': {new: {'value_type':'object', 'cardinality':'many', 'temporal':True,
                                'fields':fields, 'required':[wrap]}},
            'migrations': {old: {'predicate':new, 'wrap':wrap}}}


class Scenarios(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def create(self, case):
        workspace = self.base / case['id']
        seed = scenario.seed(workspace, case, Core, Evolution)
        reviewer = Evolution(workspace, writable=True, can_execute=True)
        worker = Evolution(workspace, writable=True, worker_id='fixture-worker')
        return workspace, seed, reviewer, worker

    def draft(self, case, worker, contract=None):
        def handler(context, *, timeout):
            if context['type'] == 'domain-draft':
                return {'contract': contract or proposed(case), 'rationale':'Fictional preservation and temporal query fixture.'}
            if context['type'] == 'domain-evaluate':
                return {'candidate_id':context['inputs']['candidate_id']}
            raise AssertionError('Unexpected worker type')
        return evolution_worker.run(worker, handler=handler, max_jobs=8)

    def test_both_domains_promote_and_rollback_without_losing_later_claims(self):
        for case in CASES:
            with self.subTest(domain=case['domain']):
                workspace, seed, reviewer, worker = self.create(case)
                result = self.draft(case, worker)
                self.assertEqual(result['blocked'], 0, result)
                candidate = [c for c in reviewer.discover_evolution()['candidates'] if c['status']=='awaiting_review']
                self.assertEqual(len(candidate), 1)
                reviewer.review_domain_change(scenario.op(), candidate[0]['candidate_id'], True, 'Scripted test review',
                                               reviewer.discover_evolution()['revision'])
                after = Evolution(workspace).query_domain(case['domain'])
                self.assertEqual(len(after['matches']), 3)
                self.assertEqual(len(after['provisional']), 0)
                self.assertEqual({c['claim_id'] for c in after['matches']}, set(seed['claim_ids']))
                # A later dated claim must survive rollback even when it no longer fits.
                newest = copy.deepcopy(case['claims'][-1]); newest.pop('locator')
                newest['effective_from'] = '2027-01-01'
                source = after['matches'][-1]['sources']
                added = reviewer.capture_claim(scenario.op(), case['domain'], 'Another fictional subject',
                    sources=source, expected_revision=reviewer.discover_evolution()['revision'], **newest)
                reviewer.rollback_domain(scenario.op(), case['domain'], 1, 'Scripted rollback with intervening write',
                                         reviewer.discover_evolution()['revision'])
                rolled = Evolution(workspace).query_domain(case['domain'])
                self.assertEqual(rolled['version'], 1)
                self.assertEqual(len(rolled['matches']) + len(rolled['provisional']), 4)
                self.assertIn(added['result']['claim_id'], {c['claim_id'] for c in rolled['provisional']})

    def test_failed_candidate_cannot_promote_and_readonly_cannot_review(self):
        case=CASES[0]; workspace, seed, reviewer, worker=self.create(case)
        self.draft(case, worker, contract=case['initial_contract'])
        failed=[c for c in reviewer.discover_evolution()['candidates'] if c['status']=='evaluation_failed']
        self.assertEqual(len(failed),1)
        with self.assertRaises(ValueError):
            reviewer.review_domain_change(scenario.op(),failed[0]['candidate_id'],True,'Cannot approve failed proposal',reviewer.discover_evolution()['revision'])
        with self.assertRaises(PermissionError):
            Evolution(workspace,writable=True).review_domain_change(scenario.op(),failed[0]['candidate_id'],False,'Reader cannot review',reviewer.discover_evolution()['revision'])
        reviewer.review_domain_change(scenario.op(),failed[0]['candidate_id'],False,'Fixture rejects no-benefit proposal',reviewer.discover_evolution()['revision'])
        self.assertEqual(reviewer.query_domain(case['domain'])['version'],1)

    def test_correction_stales_proposal_and_survives_source_withdrawal(self):
        case=CASES[0]; workspace,seed,reviewer,worker=self.create(case)
        self.draft(case,worker)
        candidate=[c for c in reviewer.discover_evolution()['candidates'] if c['status']=='awaiting_review'][0]
        claim=seed['claim_ids'][1]
        approval=owner_word(Core(workspace,writable=True))
        reviewer.correct_claim(scenario.op(),claim,{'organization':'Quartz Works','role':'reviewer'},
                               'Explicit fictional user correction',reviewer.discover_evolution()['revision'],**approval)
        with self.assertRaises(ValueError):
            reviewer.review_domain_change(scenario.op(),candidate['candidate_id'],True,'Stale review',reviewer.discover_evolution()['revision'])
        core=Core(workspace,writable=True)
        core.withdraw_input(operation_id=scenario.op(),source_id=seed['source'],reason='Fictional source withdrawal',expected_revision=core.discover()['revision'])
        view=reviewer.query_domain(case['domain'])
        visible=view['matches']+view['provisional']
        self.assertEqual([c['claim_id'] for c in visible],[claim])
        corrected=visible[0]
        self.assertEqual(corrected['value']['role'],'reviewer')
        # Only the user's saved words support the corrected value; the earlier source and author stay as history.
        self.assertEqual([e['source_id'] for e in corrected['evidence']],[approval['approval_sources'][0]['source_id']])
        self.assertEqual((corrected['approval'],corrected['approved_by']),('explicit',approval['approved_by']))
        self.assertIn('Fictional source publisher',corrected['original_authors'])

    def test_duplicate_nomination_is_one_live_job_and_expired_worker_is_fenced(self):
        case=CASES[0]; workspace,seed,reviewer,_=self.create(case)
        for _ in range(2):
            reviewer.nominate_domain(scenario.op(),case['domain'],'same gap',reviewer.discover_evolution()['revision'])
        clock=[1000]
        first=Evolution(workspace,writable=True,worker_id='first',clock=lambda:clock[0])
        second=Evolution(workspace,writable=True,worker_id='second',clock=lambda:clock[0])
        jobs=first.list_evolution_work()['eligible']
        self.assertEqual(len(jobs),1)
        job=jobs[0]['work_id']; attempt=first.claim_evolution_work(scenario.op(),job)['result']['attempt']
        first.checkpoint_evolution_work(scenario.op(),job,attempt,'Resume after this checkpoint')
        clock[0]+=301
        renewed=second.claim_evolution_work(scenario.op(),job)['result']['attempt']
        self.assertGreater(renewed,attempt)
        self.assertEqual(second.get_evolution_work(job,renewed)['checkpoint'],'Resume after this checkpoint')
        with self.assertRaises(ValueError):
            first.submit_evolution_result(scenario.op(),job,attempt,{'contract':proposed(case),'rationale':'Expired attempt'})

if __name__=='__main__':
    unittest.main()
