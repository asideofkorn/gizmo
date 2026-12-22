"""Independently synthetic PostgreSQL integrity and recovery tests.

Set GIZMO_TEST_PG_DSN to the isolated local test database. These tests never
attach clients, invoke Git, restore archived fixtures, or use personal sources.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from uuid import uuid4

from postgres_store import PostgresStore
import read_session
from store import Conflict


@unittest.skipUnless(os.environ.get('GIZMO_TEST_PG_DSN'),'Dedicated PostgreSQL test database required')
class PostgresStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'workspace'
        self.workspace='synthetic-storage-'+uuid4().hex
        self.store=PostgresStore.initialize(self.root,os.environ['GIZMO_TEST_PG_DSN'],self.workspace,dsn_env='GIZMO_TEST_PG_DSN')

    def source(self,text='Original line',roles=None):
        def apply(state,rev):
            state.setdefault('inputs',{})['input-fiction']={'source_id':'input-fiction','path':'inputs/fiction.md',
                'operation_id':'source','content_sha256':'synthetic',**({'allowed_roles':roles} if roles else {})}
            state.write_bytes('inputs/fiction.md',text.encode())
            return {'source_id':'input-fiction'}
        return self.store.transact('source',{'text':text},None,apply)

    def test_revision_receipt_and_conflict_are_atomic_and_survive_new_instance(self):
        before=self.store.read()[0]
        receipt=self.source()
        self.assertTrue(receipt['revision'].startswith('pg:'))
        restarted=PostgresStore(self.root)
        self.assertEqual(restarted.receipt('source'),receipt)
        replay=restarted.transact('source',{'text':'Original line'},before,lambda *args:self.fail('Replay reran apply'))
        self.assertEqual(replay,receipt)
        with self.assertRaises(Conflict):
            restarted.transact('source',{'text':'different'},None,lambda *args:None)
        # A write based on a revision from before the source changes the source: refused.
        def stale(state,rev):
            state['inputs']['input-fiction']['content_sha256']='stale view'
            return {'stale':True}
        with self.assertRaisesRegex(Conflict,'Workspace revision changed'):
            restarted.transact('stale',{},before,stale)
        self.assertEqual(restarted.guard_token(),1)
        self.assertIsNone(restarted.receipt('stale'))

    def test_constraint_failure_does_not_publish_state_receipt_or_event(self):
        revision=self.store.read()[0]
        def broken(state,rev):
            state['jobs']={'bad':{'spec':{'type':'fixture','version':1},'status':'claimed','attempt':0}}
            state.write_bytes('input.txt',b'should roll back')
            return {'status':'claimed'}
        with self.assertRaises(Exception):
            self.store.transact('invalid',{},revision,broken)
        self.assertEqual(self.store.read(),(revision,{}))
        self.assertIsNone(self.store.receipt('invalid'))
        self.assertEqual(self.store.guard_token(),0)
        with self.assertRaises(FileNotFoundError):self.store.read()[1].read_bytes('input.txt')

    def test_simultaneous_publications_have_one_winner(self):
        barrier=threading.Barrier(2)
        base=self.store.read()[0]
        def writer(index):
            other=PostgresStore(self.root)
            calls=[]
            def apply(state,rev):
                calls.append(rev)
                if len(calls)==1:barrier.wait(timeout=10)  # The loser is re-validated on fresh state.
                state['winner']=index
                return {'winner':index}
            try:return other.transact('race-'+str(index),{'index':index},base,apply)
            except Conflict:return None
        with ThreadPoolExecutor(2) as executor:
            results=list(executor.map(writer,(1,2)))
        self.assertEqual(sum(result is not None for result in results),1)
        self.assertEqual(self.store.guard_token(),1)
        winner=next(result for result in results if result)
        self.assertEqual(self.store.read()[1]['winner'],winner['result']['winner'])

    def test_historical_source_payload_and_current_revocation_are_independent(self):
        first=self.source()
        def revise(state,rev):
            state.write_bytes('inputs/fiction.md',b'Revised line')
            state['inputs']['input-fiction']['content_sha256']='new'
            return {'source_id':'input-fiction'}
        second=self.store.transact('revise',{},first['revision'],revise)
        snapshot=self.store.read()[1]
        self.assertEqual(snapshot.source_bytes('inputs/fiction.md',first['revision']),b'Original line')
        self.assertEqual(snapshot.read_bytes('inputs/fiction.md'),b'Revised line')
        self.assertEqual(snapshot.source_revision('inputs/fiction.md'),second['revision'])
        def deny(state,rev):
            state['inputs']['input-fiction']['allowed_roles']=['operator']
            return {'source_id':'input-fiction'}
        self.store.transact('deny',{},None,deny)
        reader=self.store.sibling('core',role='reader')
        self.assertNotIn('input-fiction',reader.read()[1]['inputs'])
        self.assertNotIn('input-fiction',reader.historical_state(first['revision'])['inputs'])
        with self.assertRaises(PermissionError):reader._file('inputs/fiction.md',first['revision'])
        self.assertEqual(reader.receipt('source')['result']['status'],'unavailable')
        self.assertEqual(self.store._file('inputs/fiction.md',first['revision'])[1],b'Original line')

    def relocate(self,first,*,keep_old=False):
        def move(state,rev):
            state['inputs']['input-fiction']['path']='inputs/relocated.md'
            state.write_bytes('inputs/relocated.md',b'Relocated line')
            if not keep_old:state.remove('inputs/fiction.md')
            return {'source_id':'input-fiction'}
        self.store.transact('move',{'keep_old':keep_old},first['revision'],move)
        def deny(state,rev):
            state['inputs']['input-fiction']['allowed_roles']=['operator']
            return {'source_id':'input-fiction'}
        self.store.transact('deny',{},None,deny)

    def test_relocated_source_keeps_historical_path_authorization(self):
        first=self.source()
        self.relocate(first)
        for role in ('reader','proposer','reviewer'):
            other=self.store.sibling('core',role=role)
            historical=other.historical_state(first['revision'])
            self.assertNotIn('input-fiction',historical['inputs'])
            # Direct reads, cached listings and source_bytes all see the old binding.
            with self.assertRaises(PermissionError):historical.read_bytes('inputs/fiction.md')
            with self.assertRaises(PermissionError):other._file('inputs/fiction.md',first['revision'])
            with self.assertRaises(PermissionError):other.read()[1].source_bytes('inputs/fiction.md',first['revision'])
            self.assertNotIn('inputs/fiction.md',historical.paths())
            with self.assertRaises(FileNotFoundError):historical.read_bytes('inputs/fiction.md')
            self.assertNotIn('inputs/relocated.md',other.read()[1].paths())
        historical=self.store.historical_state(first['revision'])
        self.assertIn('inputs/fiction.md',historical.paths())
        self.assertEqual(historical.read_bytes('inputs/fiction.md'),b'Original line')
        self.assertEqual(self.store.read()[1].source_bytes('inputs/fiction.md',first['revision']),b'Original line')

    def test_relocated_source_old_current_path_and_withdrawal_purge(self):
        first=self.source()
        self.relocate(first,keep_old=True)
        reader=self.store.sibling('core',role='reader')
        current=reader.read()[1]
        self.assertNotIn('inputs/fiction.md',current.paths())
        with self.assertRaises(FileNotFoundError):current.read_bytes('inputs/fiction.md')
        with self.assertRaises(PermissionError):reader._file('inputs/fiction.md',reader.read()[0])
        def withdraw(state,rev):
            old=state['inputs'].pop('input-fiction')
            state.remove(old['path'])
            state['withdrawn_inputs']={'input-fiction':{'source_id':'input-fiction','path':old['path']}}
            return {'status':'withdrawn'}
        self.store.transact('withdraw',{},None,withdraw)
        with self.assertRaises(PermissionError):self.store._file('inputs/fiction.md',first['revision'])
        # No other write may reuse a path still bound to withdrawn history.
        with self.assertRaises(PermissionError):
            self.store.transact('reuse',{},None,lambda state,rev:state.write_bytes('inputs/fiction.md',b'reuse') or {})
        self.store.purge_withdrawn()
        with self.store._connect() as conn:
            retained=conn.execute('SELECT count(*) FROM gizmo_pg_files WHERE workspace=%s AND path=ANY(%s) AND content IS NOT NULL',
                                  (self.workspace,['inputs/fiction.md','inputs/relocated.md'])).fetchone()[0]
        self.assertEqual(retained,0)

    def test_withdrawal_blocks_history_projection_and_resurrection(self):
        first=self.source()
        sub=self.store.claim_subscriber('projection','worker')
        event=self.store.pending_events(sub)[0]
        self.store.process_event(sub,event['seq'],{'answer':{'source_id':'input-fiction','text':'Original line'}})
        def withdraw(state,rev):
            old=state['inputs'].pop('input-fiction')
            state.remove(old['path'])
            state['withdrawn_inputs']={'input-fiction':{'source_id':'input-fiction','path':old['path']}}
            state.receipt_edits['source']=lambda record:{**record,'withdrawn_by':'withdraw','result':{'status':'withdrawn'}}
            return {'status':'withdrawn'}
        self.store.transact('withdraw',{},None,withdraw)
        with self.assertRaises(PermissionError):self.store._file('inputs/fiction.md',first['revision'])
        self.assertEqual(self.store.projection('projection'),{})
        self.assertEqual(self.store.receipt('source')['result']['status'],'withdrawn')
        with self.assertRaises(PermissionError):
            self.store.transact('resurrect',{},None,lambda state,rev:state.setdefault('inputs',{}).update({'input-fiction':{'path':'inputs/new.md'}}))
        self.assertIsNone(self.store.receipt('resurrect'))

    def test_commit_order_outbox_and_independent_subscribers(self):
        started=threading.Event();release=threading.Event()
        def slow(state,rev):
            started.set();self.assertTrue(release.wait(10));state['slow']=True;return {'status':'slow'}
        with ThreadPoolExecutor(1) as executor:
            future=executor.submit(self.store.transact,'slow',{},None,slow)
            self.assertTrue(started.wait(10))
            work=self.store.sibling('work')
            work.transact('fast',{},None,lambda state,rev:state.update(fast=True) or {'status':'fast'})
            subscriber=self.store.claim_subscriber('one','owner')
            committed=self.store.pending_events(subscriber)
            self.assertEqual([(e['seq'],e['scope']) for e in committed],[(1,'work')])
            release.set();future.result(timeout=15)
        events=self.store.pending_events(subscriber)
        self.assertEqual([(e['seq'],e['scope']) for e in events],[(1,'work'),(2,'core')])
        two=self.store.claim_subscriber('two','other')
        self.store.process_event(subscriber,1,{'count':{'value':1}})
        self.store.process_event(subscriber,1,{'count':{'value':999}})
        self.assertEqual(self.store.projection('one')['count']['value'],1)
        self.assertEqual(len(self.store.pending_events(two)),2)
        self.assertEqual(len(self.store.pending_events(subscriber)),1)
        with self.assertRaises(Conflict):self.store.process_event(two,2)
        # Crash before ack leaves event pending; claim expiry fences old process.
        with self.store._connect() as conn:
            conn.execute("UPDATE gizmo_pg_subscribers SET lease_until=clock_timestamp()-interval '1 second' WHERE workspace=%s AND subscriber='one'",(self.workspace,))
        resumed=PostgresStore(self.root).claim_subscriber('one','replacement')
        with self.assertRaises(Conflict):self.store.process_event(subscriber,2)
        self.assertEqual([e['seq'] for e in self.store.pending_events(resumed)],[2])
        self.store.process_event(resumed,2)
        self.assertEqual(self.store.pending_events(resumed),[])

    def test_cross_workspace_revision_and_rls_isolation(self):
        receipt=self.source()
        other=PostgresStore.initialize(Path(self.temp.name)/'other',os.environ['GIZMO_TEST_PG_DSN'],'synthetic-other-'+uuid4().hex,dsn_env='GIZMO_TEST_PG_DSN')
        with self.assertRaises(ValueError):other.historical_state(receipt['revision'])
        with self.assertRaises(ValueError):other._file('inputs/fiction.md',receipt['revision'])
        self.assertIsNone(other.receipt('source'))
        with other._connect() as conn:
            # Deliberately omit the application predicate: FORCE RLS still scopes.
            rows=conn.execute('SELECT DISTINCT workspace FROM gizmo_pg_records').fetchall()
            self.assertNotIn((self.workspace,),rows)
        self.assertFalse(other.health()['superuser_connection'])

    def test_worker_profile_cannot_escalate_and_core_is_read_only(self):
        config=json.loads((self.root/'postgres.json').read_text());config['role']='proposer'
        (self.root/'postgres.json').write_text(json.dumps(config))
        with self.assertRaises(PermissionError):PostgresStore(self.root,role='operator')
        worker=PostgresStore(self.root,role='proposer')
        with self.assertRaises(PermissionError):worker.transact('forbidden',{},None,lambda *args:{})
        worker.sibling('evolution').transact('allowed',{},None,lambda state,rev:state.update(evolution_format=5) or {'ok':True})

    def test_expiry_during_validation_rejects_submission(self):
        work=self.store.sibling('work');clock=[100.0];work.clock=lambda:clock[0]
        def initial(state,rev):
            state['work_items']={'job':{'spec':{'type':'fixture','version':1},'status':'claimed','attempt':1,'worker':'one','expires_at':101.0}}
            return {'status':'claimed'}
        work.transact('claim',{},None,initial)
        def stale(state,rev):
            state['work_items']['job'].update(status='complete',result={'value':'late'})
            clock[0]=102.0
            return {'status':'complete'}
        with self.assertRaises(Conflict):work.transact('late',{},None,stale)
        self.assertEqual(work.read()[1]['work_items']['job']['status'],'claimed')
        self.assertIsNone(work.receipt('late'))

    def test_registry_withdrawal_transitively_denies_aggregate_and_entities(self):
        def initial(state,rev):
            state['source_registry']={'repository:person':{'path':'personal/person.json'}}
            state['inputs']={'aggregate':{'source_id':'aggregate','path':'inputs/aggregate.txt','sources':['repository:person']}}
            state['entities']={'person':{'source_id':'aggregate','name':'Fictional Example'}}
            state.write_bytes('personal/person.json',b'{"name":"Fictional Example"}')
            state.write_bytes('inputs/aggregate.txt',b'Fictional Example')
            return {'source_id':'aggregate'}
        receipt=self.store.transact('initial',{},None,initial)
        def revoke(state,rev):
            state['source_registry']['repository:person']['withdrawn']=True
            return {'status':'withdrawn'}
        self.store.transact('revoke',{},None,revoke)
        state=self.store.read()[1]
        self.assertEqual(state['inputs'],{})
        self.assertEqual(state['entities'],{})
        self.assertEqual(state.paths(),[])
        with self.assertRaises(PermissionError):self.store._file('inputs/aggregate.txt',receipt['revision'])
        self.assertEqual(self.store.receipt('initial')['result']['status'],'unavailable')

    def test_withdrawn_capture_cannot_be_revived_by_registry_refresh(self):
        def initial(state,rev):
            state['source_registry']={'drive:fiction':{'input_id':'old'}}
            state['inputs']={'old':{'source_id':'old','path':'old.txt','sources':['drive:fiction']}}
            state.write_bytes('old.txt',b'Private original')
            return {'source_id':'old'}
        self.store.transact('initial',{},None,initial)
        def withdraw(state,rev):
            state['inputs'].pop('old')
            state['withdrawn_inputs']={'old':{'source_id':'old','path':'old.txt'}}
            state.remove('old.txt')
            return {'status':'withdrawn'}
        self.store.transact('withdraw',{},None,withdraw)
        self.assertEqual(self.store.read()[1]['source_registry'],{})
        def refresh(state,rev):
            state['source_registry']['drive:fiction']={'input_id':'new'}
            state['inputs']['new']={'source_id':'new','path':'new.txt','sources':['drive:fiction']}
            state.write_bytes('new.txt',b'Changed source must stay withdrawn')
            return {'source_id':'new'}
        with self.assertRaises(PermissionError):self.store.transact('refresh',{},None,refresh)
        self.assertIsNone(self.store.receipt('refresh'))
        with self.assertRaises(FileNotFoundError):self.store.read()[1].read_bytes('new.txt')

    def test_future_configuration_and_unknown_role_are_rejected(self):
        path=self.root/'postgres.json';original=json.loads(path.read_text())
        for change in ({'format':2},{'format':True},{'backend':'future'},{'role':'administrator'}):
            path.write_text(json.dumps({**original,**change}))
            with self.assertRaises((Conflict,ValueError)):PostgresStore(self.root)
        path.write_text(json.dumps(original))
        self.assertEqual(PostgresStore(self.root).read()[1],{})

    def test_retained_snapshot_cache_cannot_outlive_authorization(self):
        self.source()
        snapshot=self.store.read()[1]
        self.assertEqual(snapshot.paths(),['inputs/fiction.md'])
        def revoke(state,rev):
            state['inputs']['input-fiction']['allowed_roles']=['reader']
            return {'status':'revoked'}
        self.store.transact('revoke',{},None,revoke)
        with self.assertRaises(Conflict):snapshot.read_bytes('inputs/fiction.md')
        with self.assertRaises(Conflict):snapshot.paths()

    def test_projection_rejects_unbound_content_without_advancing_cursor(self):
        self.source()
        sub=self.store.claim_subscriber('strict','owner')
        with self.assertRaises(ValueError):self.store.process_event(sub,1,{'answer':{'text':'unbound sensitive text'}})
        self.assertEqual(len(self.store.pending_events(sub)),1)
        with self.assertRaises(ValueError):self.store.process_event(sub,1,{'answer':{'source_id':'unregistered','text':'unknown'}})
        self.store.process_event(sub,1,{'answer':{'source_id':'input-fiction','text':'Original line'}})
        self.assertEqual(self.store.pending_events(sub),[])

    def test_historical_reconciliation_and_contract_follow_source_permissions(self):
        source=self.source()
        evolution=self.store.sibling('evolution')
        def evidence(state,rev):
            binding={'source_id':'input-fiction','revision':source['revision'],'locator':'lines 1-1'}
            state['jobs']={'job':{'spec':{'type':'claim-reconcile','version':1},'type':'claim-reconcile','status':'complete','attempt':0,'inputs':{'sources':[binding]}}}
            state['verifications']=[{'work_id':'job','rationale':'private reconciliation text'}]
            state['candidates']={'candidate':{'candidate_id':'candidate','domain':'fiction','source_bindings':[binding],'rationale':'private candidate text'}}
            state['domains']={'fiction':{'active_version':1,'versions':{'1':{'version':1,'candidate_id':'candidate','reason':'private review text','contract':{'predicates':{}}}}}}
            return {'status':'saved'}
        receipt=evolution.transact('evidence',{},None,evidence)
        def revoke(state,rev):
            state['inputs']['input-fiction']['allowed_roles']=['reader']
            return {'status':'revoked'}
        self.store.transact('revoke',{},None,revoke)
        retained=evolution.historical_state(receipt['revision'])
        self.assertNotIn('private',json.dumps(retained))
        self.assertEqual(retained['verifications'],[])
        self.assertEqual(retained['domains'],{})

    def test_process_crash_after_commit_can_reconcile_receipt(self):
        code="from postgres_store import PostgresStore; import os; s=PostgresStore(os.environ['TEST_ROOT']); s.transact('crash',{},None,lambda state,rev:state.update(saved=True) or {'saved':True}); os._exit(17)"
        env={**os.environ,'TEST_ROOT':str(self.root),'PYTHONPATH':str(Path(sys.modules['postgres_store'].__file__).parent)}
        result=subprocess.run([sys.executable,'-c',code],env=env,capture_output=True)
        self.assertEqual(result.returncode,17,result.stderr.decode())
        restarted=PostgresStore(self.root)
        self.assertTrue(restarted.read()[1]['saved'])
        self.assertEqual(restarted.receipt('crash')['result'],{'saved':True})
        self.assertEqual(restarted.guard_token(),1)

    def test_read_request_keeps_one_snapshot_while_another_client_publishes(self):
        self.source('Before the save')
        before=self.store.read()[0]
        other=PostgresStore(self.root)
        def change(state,rev):
            state.write_bytes('inputs/fiction.md',b'After the save')
            state['marker']='saved'
            return {'status':'saved'}
        with read_session.scope():
            revision,state=self.store.read()
            # Another client commits in the middle of this read request.
            saved=[]
            writer=threading.Thread(target=lambda:saved.append(other.transact('mid-read',{},None,change)))
            writer.start();writer.join(timeout=10)
            self.assertEqual(saved[0]['result'],{'status':'saved'})
            self.assertIsNone(self.store.receipt('mid-read'))
            self.assertEqual(PostgresStore(self.root).guard_token(),1)
            self.assertEqual(state.read_bytes('inputs/fiction.md'),b'Before the save')
            self.assertEqual(self.store.sibling('evolution').read()[0],self.store.sibling('evolution').read()[0])
            self.assertEqual(revision,before)
            session=read_session.CURRENT.get()
            connection=next(iter(session.snapshots.values()))[0]
            self.assertTrue(connection.read_only)
        # Leaving the request closed its snapshot without failing, and the next request sees the save.
        self.assertTrue(connection.closed)
        self.assertIsNotNone(self.store.receipt('mid-read'))
        with read_session.scope():
            revision,state=self.store.read()
            self.assertNotEqual(revision,before)
            self.assertEqual(state['marker'],'saved')
            self.assertEqual(state.read_bytes('inputs/fiction.md'),b'After the save')

    def test_read_request_cannot_write_through_its_snapshot(self):
        import psycopg  # Only installed where the PostgreSQL tests run.
        with read_session.scope():
            self.store.read()
            with self.store._connect() as conn:
                with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                    conn.execute('UPDATE gizmo_pg_workspaces SET seq=seq WHERE workspace=%s',(self.workspace,))
        self.assertEqual(self.store.guard_token(),0)


if __name__=='__main__':unittest.main()
