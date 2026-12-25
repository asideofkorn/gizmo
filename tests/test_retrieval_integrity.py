"""Read optimizations must keep authorization, revision and evidence boundaries."""
import copy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core import Core
from evolution import Evolution
from store import Store, Conflict
import test_evolution as fixtures


class RetrievalIntegrityTests(unittest.TestCase):
    setUp = fixtures.EvolutionTests.setUp
    rev = fixtures.EvolutionTests.rev
    op = fixtures.EvolutionTests.op
    boot = fixtures.EvolutionTests.boot
    claim = fixtures.EvolutionTests.claim

    def read(self, **kwargs):
        import read_session
        with read_session.scope():
            return self.e.query_domain('people', **kwargs)

    def test_conflict_outside_query_still_blocks_selected_candidate(self):
        self.boot();first=self.claim('employer','Example Labs');second=self.claim('employer','Sample Studio')
        result=self.read(query='Example Labs')
        self.assertNotIn(first,[x['claim_id'] for x in result['matches']])
        self.assertIn(first,[x['claim_id'] for x in result['provisional']])
        self.assertEqual(next(x for x in result['provisional'] if x['claim_id']==first)['reason'],'cardinality_conflict')

    def test_changed_withdrawn_and_protected_correction_across_requests(self):
        self.boot();first=self.claim('employer','Example Labs')
        self.assertIn(first,[x['claim_id'] for x in self.read()['matches']])
        _,state=self.core.store.read();path=state['inputs'][self.source['source_id']]['path']
        self.core.store.transact('changed',{},None,lambda s,r:s.write_bytes(path,b'changed source'))
        self.assertEqual(self.read()['matches'],[])
        self.assertEqual(self.read()['gaps'][0]['sources'][0]['availability'],'changed')
        self.e.correct_claim(self.op(),first,'User corrected studio','Explicit fictional user correction',self.rev(),**fixtures.owner_word(self.core))
        self.core.withdraw_input('withdraw',self.source['source_id'],'Fictional withdrawal',self.core.store.read()[0])
        result=self.read()
        self.assertEqual(result['matches'][0]['value'],'User corrected studio')
        self.assertTrue(result['matches'][0]['protected'])
        self.assertEqual((result['matches'][0]['authority'],result['matches'][0]['approval']),('owner_approved','explicit'))

    def test_request_reuse_work_counts_and_concurrent_publication_fence(self):
        import read_session
        import request_metrics
        attempt=request_metrics.Attempt('fixture');token=request_metrics.CURRENT.set(attempt)
        try:
            with read_session.scope():
                one=self.core.store.read();two=self.core.store.read()
                self.assertIs(one[1],two[1])
            self.assertEqual(attempt.counts['state_loads'],1)
            self.assertGreater(attempt.counts['state_cache_hits'],0)
        finally:request_metrics.CURRENT.reset(token)
        with self.assertRaises(Conflict):
            with read_session.scope():
                self.core.store.read()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(self.core.store.transact,'concurrent',{},None,lambda s,r:s.update(marker='new')).result()
                self.assertNotIn('marker',self.core.store.read()[1])
        with read_session.scope():self.assertEqual(self.core.store.read()[1]['marker'],'new')

    def test_only_pinned_entries_escape_the_cache_limits(self):
        import read_session
        with patch.multiple(read_session,MAX_BYTES=1000,MAX_ENTRIES=8),read_session.scope():
            session=read_session.CURRENT.get()
            state={'rows':['x'*5000]}
            self.assertIs(read_session.memo('state','core',lambda:state),state)
            self.assertIs(read_session.memo('state','core',lambda:self.fail('reloaded')),state)
            self.assertEqual(session.bytes,0)  # the state leaves the whole budget to the bounded entries
            for n in range(4):read_session.memo('blob',n,lambda:b'y'*400)
            self.assertEqual(sum(key[0]=='blob' for key in session.cache),2)
            self.assertLessEqual(session.bytes,1000)
            for n in range(20):read_session.memo('source',n,lambda:1,clone=True)
            self.assertEqual(len(session.cache),8)
            read_session.memo('authorization','reader',lambda:frozenset())
            self.assertIn(('authorization','reader'),session.cache)
        self.assertIsNone(read_session.CURRENT.get())

    def test_workspace_isolation_and_no_persistent_index_authority(self):
        import read_session
        with TemporaryDirectory() as folder:
            other=Path(folder)/'other';shutil.copytree(self.root,other)
            store=Store(other);store.transact('other',{},None,lambda s,r:s.update(marker='other workspace'))
            with read_session.scope():
                self.assertNotIn('marker',self.core.store.read()[1])
                self.assertEqual(store.read()[1]['marker'],'other workspace')
            (self.root/'.gizmo-core').mkdir(exist_ok=True)
            (self.root/'.gizmo-core/search.sqlite').write_bytes(b'stale untrusted index')
            self.boot();claim=self.claim('employer','Example Labs')
            self.assertIn(claim,[x['claim_id'] for x in self.read()['matches']])

    def test_read_profile_still_denies_mutations_and_contract_inspection_is_explicit(self):
        self.boot();self.claim('employer','Example Labs')
        with patch.object(self.e,'_public_contract',side_effect=AssertionError('ordinary read inspected full contract')):
            self.read()
        inspected=self.read(include_contract=True)
        self.assertIn('contract',inspected['contract'])
        with self.assertRaises(PermissionError):
            Evolution(self.root).correct_claim('deny','fictional','value','reason',self.rev())

    def test_source_entity_merge_invalidates_next_request(self):
        source=self.source['source_id']
        first=self.core.capture_entity('first','Avery Example',[source],self.core.store.read()[0],kind='person')['result']['entity_id']
        second=self.core.capture_entity('second','A. Example',[source],self.core.store.read()[0],kind='person')['result']['entity_id']
        self.boot()
        claim=self.e.capture_claim('entity-claim','people',second,'employer','Example Labs',[self.source],self.rev())['result']['claim_id']
        before=self.read(query=second)
        self.assertIn(claim,[x['claim_id'] for x in before['matches']])
        yes=self.core.capture_input(operation_id='yes',title='Fictional answer',input_type='observation',
            content='Fixture agent: Same person? Fictional owner: Yes.',coverage='full',author='Fictional owner',captured=None,
            tags=['fixture'],expected_revision=self.core.store.read()[0],trust='trusted')['result']['source_id']
        self.core.confirm_identity('merge',[{'entity_id':first,'other_id':second,'answer':'same'}],
                                   expected_revision=self.core.store.read()[0], basis='Fictional explicit confirmation',
                                   approved_by=first, approval_sources=[yes])
        after=self.read(subject='Avery Example')
        self.assertEqual(after['subject_scope']['entity_id'],first)
        self.assertIn(claim,[x['claim_id'] for x in after['matches']])
