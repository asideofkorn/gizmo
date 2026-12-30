"""Bounded recovery uses source-authored expectations, not schema success."""
from pathlib import Path
import unittest
from unittest.mock import patch
import test_evolution as fixtures
from core import Core


class BoundedRetrievalTests(unittest.TestCase):
    setUp=fixtures.EvolutionTests.setUp
    rev=fixtures.EvolutionTests.rev
    op=fixtures.EvolutionTests.op
    boot=fixtures.EvolutionTests.boot
    claim=fixtures.EvolutionTests.claim

    def test_passage_recovery_preserves_coverage_and_rejects_wrong_revision(self):
        saved=self.core.capture_input('large','Historic tracker','observation',
            '\n'.join(f'Row {i}: saved label only; current status unverified.' for i in range(300)),
            'excerpt','Fictional author','2031-01-01',['fixture'],self.core.store.read()[0])
        reader=Core(self.root)
        result=reader.get_input_passage(saved['result']['source_id'],saved['revision'],201,202)
        self.assertIn('Row 200',result['content']);self.assertNotIn('Row 199',result['content'])
        self.assertEqual(result['coverage'],'excerpt');self.assertEqual(result['author'],'Fictional author')
        self.assertEqual(result['locator'],'lines 201-202');self.assertTrue(result['more_before']);self.assertTrue(result['more_after'])
        with self.assertRaises(ValueError):reader.get_input_passage(saved['result']['source_id'],'0'*40,201,202)
        for start,end in ((0,2),(3,2),(1,301),(299,301)):
            with self.assertRaises(ValueError):reader.get_input_passage(saved['result']['source_id'],saved['revision'],start,end)
        longer=reader.get_input_passage(saved['result']['source_id'],saved['revision'],1,250)
        self.assertEqual(longer['locator'],'lines 1-200');self.assertEqual(longer['truncated']['next_start_line'],201)
        self.core.withdraw_input('withdraw',saved['result']['source_id'],'fixture',self.core.store.read()[0])
        self.assertEqual(reader.get_input_passage(saved['result']['source_id'],saved['revision'],201,202)['status'],'withdrawn')

    def test_saved_recipe_is_labeled_and_unrelated_canonical_candidate_is_not_substituted(self):
        saved=self.core.capture_input('recipe','Apricot Moon Pudding','recipe','Ingredients: apricots, rice.\nSimmer.',
            'excerpt','Fictional cook','2031-01-01',['fixture'],self.core.store.read()[0])
        wrong={'kind':'recipe','domain':'recipes','source_id':'pumpkin-pudding','name':'Pumpkin Pudding'}
        with patch('core.recipe_domain.search',return_value=[wrong]):
            result=Core(self.root).get_context('Apricot Moon Pudding',domain='recipes')
        found=next(x for x in result['matches'] if x['source_id']==saved['result']['source_id'])
        self.assertEqual(found['retrieval_role'],'saved_input_fallback')
        self.assertEqual(found['canonical_status'],'not_established')
        self.assertEqual(found['coverage'],'excerpt')
        self.assertTrue(result['canonical_candidates'])
        self.assertNotIn(wrong,result['matches'])
        self.assertEqual(result['answer_sufficiency'],'not_assessed')

    def test_reference_only_is_never_a_full_recipe(self):
        saved=self.core.capture_input('ref','Cloudberry Tarts','recipe','https://example.invalid/tarts',
            'reference','Fictional cook','2031-01-01',['fixture'],self.core.store.read()[0],source_url='https://example.invalid/tarts')
        result=Core(self.root).get_context('Cloudberry Tarts',domain='recipes')
        found=next(x for x in result['matches'] if x['source_id']==saved['result']['source_id'])
        self.assertEqual(found['coverage'],'reference');self.assertEqual(found['capture_kind'],'reference')
        self.assertNotIn('ingredients',found)

    def test_ranking_pagination_conflicts_and_unknown_answer_are_separate(self):
        self.boot();first=self.claim('employer','Example Labs');self.claim('employer','Sample Studio')
        result=self.e.query_domain('people',query='Example Labs',limit=1)
        self.assertEqual(result['status'],'registered')
        self.assertEqual(result['retrieval_status'],'candidates')
        self.assertEqual(result['answer_sufficiency'],'not_assessed')
        self.assertEqual(result['matches'],[])
        self.assertEqual(result['provisional'][0]['claim_id'],first)
        self.assertEqual(result['provisional'][0]['reason'],'cardinality_conflict')
        empty=self.e.query_domain('people',query='unseen-referral')
        self.assertEqual(empty['retrieval_status'],'no_match_in_scope')
        with self.assertRaises(ValueError):self.e.query_domain('people',limit=0)
        with self.assertRaises(ValueError):self.e.query_domain('people',offset=-1)

    def test_ordinary_question_words_do_not_claim_missing_evidence(self):
        self.core.capture_observation('contacts','contacts','Cedar contacts','Avery is a designer. Quinn is an engineer.',
            [self.source['source_id']],self.core.store.read()[0])
        result=Core(self.root).get_context('Who are my Cedar contacts and what are their roles?',domain='contacts')
        self.assertIn('Avery',str(result['matches']))
        self.assertEqual(result['answer_sufficiency'],'not_assessed')
        self.assertEqual(result['status'],'candidates')

    def test_pagination_recovers_all_candidates_beyond_first_hundred(self):
        import copy
        import read_session
        self.boot(); original=self.claim('employer','Initial value')
        def many(state, revision):
            template=state['claims'][original]
            for n in range(130):
                row=copy.deepcopy(template); key=f'cl-{n:024x}'
                row['claim_id']=key;row['subject']=f'Person {n}'
                row['versions'][-1]['value']=f'Entry {n}'
                state['claims'][key]=row
        self.e.store.transact('pagination-fixture',{},self.rev(),many)
        seen=[]; offset=0
        while True:
            with read_session.scope():result=Core(self.root).get_context('Entry',domain='people',limit=20,offset=offset)
            seen.extend(x['claim_id'] for x in result['matches'])
            self.assertLessEqual(len(result['matches']),20)
            following=result['next_offset']
            if following is None:break
            self.assertGreater(following,offset);self.assertLess(following,200)
            offset=following
        self.assertEqual(len(seen),130);self.assertEqual(len(set(seen)),130)

    def test_leading_blank_lines_do_not_shift_evidence_locators(self):
        saved=self.core.capture_input('leading','Source lines','observation','\nFirst sentence.\nSecond sentence.',
            'full','Fictional author','2031-01-01',['fixture'],self.core.store.read()[0])
        binding={'source_id':saved['result']['source_id'],'revision':saved['revision'],'locator':'line 2'}
        self.assertEqual(self.e._sources([binding],include_content=True)[0]['content'],'First sentence.')
        passage=Core(self.root).get_input_passage(binding['source_id'],binding['revision'],2,2)
        self.assertEqual(passage['content'],'First sentence.')
