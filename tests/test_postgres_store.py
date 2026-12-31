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

# Core rewrites the store's bare stale-revision refusal into one that says how to retry.
STALE_RETRY = r'^Workspace revision changed: expected_revision is no longer the current revision.*same operation_id\.$'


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
        # A stale write with no listed operation name is refused before it runs.
        with self.assertRaisesRegex(Conflict,r'^Workspace revision changed\.$'):
            restarted.transact('stale',{},before,lambda *args:self.fail('A strict stale write ran'))
        # One checked per record that changes the record published after its revision: refused at commit.
        def stale(state,rev):
            state['inputs']['input-fiction']['content_sha256']='stale view'
            return {'stale':True}
        from unittest import mock
        import postgres_store
        with mock.patch.dict(postgres_store.PER_RECORD_OPERATIONS,{('core','fixture_write'):lambda payload,old:set()}):
            with self.assertRaisesRegex(Conflict,'a record this write changes or reads was changed after expected_revision'):
                restarted.transact('stale-record',{'tool':'fixture_write'},before,stale)
        self.assertEqual(restarted.guard_token(),1)
        self.assertIsNone(restarted.receipt('stale'))
        self.assertIsNone(restarted.receipt('stale-record'))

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



WRITERS = 12


@unittest.skipUnless(os.environ.get('GIZMO_TEST_PG_DSN'), 'Dedicated PostgreSQL test database required')
class PerRecordConcurrencyTests(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        import postgres_store
        # Store-level tests below write with a fictional operation checked per record.
        patcher = mock.patch.dict(postgres_store.PER_RECORD_OPERATIONS, {('core', 'fixture_write'): lambda payload, old: set()})
        patcher.start()
        self.addCleanup(patcher.stop)
        from core import Core
        from postgres_store import PostgresStore
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'workspace'
        self.workspace = 'synthetic-concurrency-' + uuid4().hex
        PostgresStore.initialize(self.root, os.environ['GIZMO_TEST_PG_DSN'], self.workspace, dsn_env='GIZMO_TEST_PG_DSN')
        self.core = Core(self.root, writable=True)
        lines = ''.join(f'Fictional chore {n}: tidy shelf {n}.\n' for n in range(WRITERS))
        saved = self.core.capture_input(operation_id='op-input', title='Fictional chores', input_type='observation',
                                        content=lines, author='Fixture author', captured='2026-12-01',
                                        coverage='full', tags=['fixture'], expected_revision=self.rev())
        self.source = (saved['result']['source_id'], saved['revision'])

    def rev(self):
        return self.core.store.read()[0]

    def fresh_core(self):
        from core import Core
        return Core(self.root, writable=True)  # One connection set per simulated agent.

    def tasks(self, count):
        return [self.core.capture_task(f'op-task-{n}', *self.source, f'Tidy shelf {n}', self.rev(),
                                       locator=f'line {n + 1}')['result']['task_id'] for n in range(count)]

    def run_together(self, calls):
        barrier = threading.Barrier(len(calls))
        def run(call):
            barrier.wait(timeout=30)
            try:
                return call()
            except Conflict as error:
                return error
        with ThreadPoolExecutor(len(calls)) as pool:
            return list(pool.map(run, calls))

    def test_concurrent_writers_to_different_records_all_succeed(self):
        ids = self.tasks(WRITERS)
        base = self.rev()
        cores = [self.fresh_core() for _ in ids]
        results = self.run_together([
            (lambda core=core, n=n, task=task: core.update_task(f'op-edit-{n}', task, 'fixture rename', base,
                                                                title=f'Tidy shelf {n} twice'))
            for n, (core, task) in enumerate(zip(cores, ids))])
        self.assertEqual([r for r in results if isinstance(r, Conflict)], [])
        state = self.core.store.read()[1]
        self.assertEqual(sorted(state['personal_tasks'][t]['title'] for t in ids),
                         sorted(f'Tidy shelf {n} twice' for n in range(WRITERS)))
        # Concurrent captures (new records) do not conflict either.
        captures = self.run_together([
            (lambda core=core, n=n: core.capture_task(f'op-more-{n}', *self.source, f'Dust shelf {n}', base,
                                                       locator=f'line {n + 1} again'))
            for n, core in enumerate(self.fresh_core() for _ in range(WRITERS))])
        self.assertEqual([r for r in captures if isinstance(r, Conflict)], [])
        self.assert_gapless()

    def test_concurrent_writers_to_the_same_record_have_exactly_one_winner(self):
        task, = self.tasks(1)
        base = self.rev()
        results = self.run_together([
            (lambda core=core, n=n: core.update_task(f'op-same-{n}', task, 'fixture rename', base,
                                                      title=f'Tidy shelf by writer {n}'))
            for n, core in enumerate(self.fresh_core() for _ in range(WRITERS))])
        winners = [r for r in results if not isinstance(r, Conflict)]
        losers = [r for r in results if isinstance(r, Conflict)]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), WRITERS - 1)
        for error in losers:
            self.assertIn('Workspace revision changed', str(error))
            self.assertIn('record this write changes', str(error))
        self.assertEqual(self.core.store.read()[1]['personal_tasks'][task]['title'],
                         winners[0]['result']['title'])
        self.assert_gapless()

    def test_stale_revision_is_accepted_when_nothing_the_write_changes_moved(self):
        first, second = self.tasks(2)
        stale = self.rev()
        self.core.update_task('op-first', first, 'fixture rename', stale, title='Tidy the first shelf')
        self.assertNotEqual(self.rev(), stale)
        accepted = self.core.update_task('op-second', second, 'fixture rename', stale, title='Tidy the second shelf')
        self.assertEqual(accepted['revision'], self.rev())
        # A write based on a stale view of the same record still conflicts.
        with self.assertRaisesRegex(Conflict, 'Workspace revision changed'):
            self.core.update_task('op-first-again', first, 'fixture rename', stale, title='Tidy it differently')
        # An unknown revision is refused as before.
        with self.assertRaisesRegex(Conflict, 'Workspace revision changed'):
            self.core.update_task('op-unknown', second, 'fixture rename', 'pg:unknown', title='Never saved')
        self.assert_gapless()

    def test_retry_with_the_same_operation_id_returns_the_original_receipt(self):
        task, = self.tasks(1)
        stale = self.rev()
        receipt = self.core.update_task('op-once', task, 'fixture rename', stale, title='Tidy once')
        self.core.capture_task('op-later', *self.source, 'Tidy later', self.rev(), locator='line 2')
        token = self.core.store.guard_token()
        again = self.fresh_core().update_task('op-once', task, 'fixture rename', stale, title='Tidy once')
        self.assertEqual(again, receipt)
        self.assertEqual(self.core.store.guard_token(), token)  # Nothing new was published.
        with self.assertRaisesRegex(Conflict, 'different request'):
            self.core.update_task('op-once', task, 'fixture rename', stale, title='Tidy twice')

    def test_a_stale_claim_capture_is_refused(self):
        # A later-dated capture closes an earlier open-ended claim only in the view, without changing
        # its record, so a per-record check could not see that claim: capture keeps the whole-scope check.
        from evolution import Evolution
        evolution = Evolution(self.root, writable=True)
        source = {'source_id': self.source[0], 'revision': self.source[1], 'locator': 'line 1'}
        stale = evolution.discover_evolution(include_details=False)['revision']
        evolution.capture_claim('op-claim-1', 'shelves', 'shelf-1', 'state', 'tidy', [source], stale)
        with self.assertRaisesRegex(Conflict, r'^Workspace revision changed: .* current evolution revision.*same operation_id\.$'):
            evolution.capture_claim('op-claim-2', 'cupboards', 'cupboard-2', 'state', 'dusty', [source], stale)
        current = evolution.discover_evolution(include_details=False)['revision']
        evolution.capture_claim('op-claim-3', 'cupboards', 'cupboard-2', 'state', 'dusty', [source], current)
        self.assert_gapless()

    # The task operations read only their task and its withdrawal tombstone (see _task_reads).
    def test_a_stale_task_write_is_refused_once_the_task_was_withdrawn(self):
        first, second = self.tasks(2)
        stale = self.rev()
        self.core.withdraw_record('op-withdraw-task', first, 'fixture withdrawal', self.rev())
        # Withdrawal removes the stored task, so a stale write no longer finds the record its check
        # needs (see _task_reads) and is refused as a whole-scope conflict before it runs.
        with self.assertRaisesRegex(Conflict, STALE_RETRY):
            self.core.update_task('op-edit-gone', first, 'fixture rename', stale, title='Gone')
        with self.assertRaisesRegex(Conflict, STALE_RETRY):
            self.core.set_task_status('op-done-gone', first, 'completed', stale)
        self.core.set_task_status('op-done-other', second, 'completed', stale)  # Another task: accepted.
        self.assertNotIn(first, self.core.store.read()[1].get('personal_tasks', {}))
        self.assert_gapless()

    def test_a_stale_task_write_is_refused_once_a_tombstone_names_the_task(self):
        task, = self.tasks(1)
        stale = self.rev()
        # A tombstone published for the task after stale, with the task left stored (withdraw_record
        # removes it too). Loading hides tombstoned records, so the write finds no stored task and is
        # refused as a whole-scope conflict; the tombstone in _task_reads is a second guard.
        def tombstone(state, rev):
            state.setdefault('withdrawn_records', {})[task] = {'source_id': task, 'status': 'withdrawn'}
            return {}
        self.core.store.transact('op-tombstone', {}, self.rev(), tombstone)
        with self.assertRaisesRegex(Conflict, STALE_RETRY):
            self.core.set_task_status('op-done-tombstoned', task, 'completed', stale)

    def test_a_stale_status_change_is_refused_when_its_task_changed(self):
        first, second = self.tasks(2)
        stale = self.rev()
        self.core.update_task('op-rename', first, 'fixture rename', self.rev(), title='Tidy the top shelf')
        with self.assertRaisesRegex(Conflict, 'a record this write changes or reads'):
            self.core.set_task_status('op-done-stale', first, 'completed', stale)
        self.core.set_task_status('op-done-second', second, 'completed', stale)
        self.assertEqual(self.core.store.read()[1]['personal_tasks'][second]['status'], 'completed')
        self.assert_gapless()

    def test_a_stale_task_edit_quoting_evidence_is_refused(self):
        task, = self.tasks(1)
        stale = self.rev()
        self.core.capture_task('op-unrelated', *self.source, 'Dust shelf 0', self.rev(), locator='line 1 again')
        with self.assertRaisesRegex(Conflict, STALE_RETRY):
            self.core.update_task('op-priority', task, 'fixture priority', stale, priority='high',
                                  priority_evidence='Fictional chore 0')
        self.assert_gapless()

    # Store-level refusals, on fictional collections and files.
    def notes(self, operation_id, revision, collection='standing_rules', **changes):
        """Publish changes to fictional records of a collection (a record each), or of a top-level
        field outside the collections (stored as one record); a value of None deletes the entry."""
        def apply(state, rev):
            notes = state.setdefault(collection, {})
            for key, value in changes.items():
                if value is None:
                    notes.pop(key)
                else:
                    notes[key] = value
            return {'notes': sorted(changes)}
        return self.core.store.transact(operation_id, {'tool': 'fixture_write', 'collection': collection, 'notes': changes},
                                        revision, apply)

    def file(self, operation_id, revision, path, text):
        return self.core.store.transact(operation_id, {'tool': 'fixture_write', 'path': path, 'text': text}, revision,
                                        lambda state, rev: state.write_bytes(path, text.encode()) or {'path': path})

    def test_stale_write_to_a_file_changed_since_conflicts(self):
        self.file('op-file-a', self.rev(), 'fixture/a.md', 'first')
        stale = self.rev()
        self.file('op-file-a-2', stale, 'fixture/a.md', 'second')
        with self.assertRaisesRegex(Conflict, 'a file this write changes was changed after expected_revision'):
            self.file('op-file-a-3', stale, 'fixture/a.md', 'third')
        self.file('op-file-b', stale, 'fixture/b.md', 'other file')  # A different file is accepted.
        self.assertEqual(self.core.store.read()[1].read_bytes('fixture/a.md'), b'second')
        self.assert_gapless()

    def test_stale_writes_across_a_deletion_conflict(self):
        self.notes('op-notes', self.rev(), n1={'text': 'one'}, n2={'text': 'two'})
        stale = self.rev()
        self.notes('op-delete', stale, n1=None)
        with self.assertRaisesRegex(Conflict, 'a record this write changes or reads was changed after expected_revision'):
            self.notes('op-revive', stale, n1={'text': 'revived'})
        self.notes('op-other', stale, n2={'text': 'two, edited'})  # The untouched note is accepted.
        self.assertNotIn('n1', self.core.store.read()[1]['standing_rules'])
        # Deleting a record that changed since the named revision conflicts as well.
        with self.assertRaisesRegex(Conflict, 'a record this write changes or reads was changed after expected_revision'):
            self.notes('op-stale-delete', stale, n2=None)
        self.assertEqual(self.core.store.read()[1]['standing_rules']['n2'], {'text': 'two, edited'})
        self.assert_gapless()

    def test_a_top_level_field_is_one_record(self):
        self.notes('op-field', self.rev(), collection='fixture_field', n1={'text': 'one'}, n2={'text': 'two'})
        stale = self.rev()
        self.notes('op-field-1', stale, collection='fixture_field', n1={'text': 'one, edited'})
        with self.assertRaisesRegex(Conflict, 'a record this write changes or reads was changed after expected_revision'):
            self.notes('op-field-2', stale, collection='fixture_field', n2={'text': 'two, edited'})

    def test_revision_older_than_a_purge_is_refused(self):
        store = self.core.store
        def source(state, rev):
            state.setdefault('inputs', {})['input-purgeable'] = {
                'source_id': 'input-purgeable', 'path': 'inputs/purgeable.md', 'operation_id': 'op-purgeable',
                'content_sha256': 'synthetic'}
            state.write_bytes('inputs/purgeable.md', b'Fictional line to purge')
            return {'source_id': 'input-purgeable'}
        store.transact('op-purgeable', {}, None, source)
        def withdraw(state, rev):
            old = state['inputs'].pop('input-purgeable')
            state.remove(old['path'])
            state.setdefault('withdrawn_inputs', {})['input-purgeable'] = {'source_id': 'input-purgeable',
                                                                            'path': old['path']}
            return {'status': 'withdrawn'}
        stale = self.rev()
        store.transact('op-withdraw', {}, None, withdraw)
        self.notes('op-before-purge', stale, n1={'text': 'accepted'})  # Untouched since stale: accepted.
        self.assertEqual(store.purge_withdrawn()['purged_sources'], 1)
        with self.assertRaisesRegex(Conflict, r'^Workspace revision changed\.$'):
            self.notes('op-after-purge', stale, n2={'text': 'refused'})
        self.notes('op-current', self.rev(), n2={'text': 'accepted'})

    def test_retries_stop_after_the_last_attempt_with_a_plain_conflict(self):
        import postgres_store
        from unittest import mock
        rival = self.core.store.sibling('core')
        calls = []
        def apply(state, rev):
            # Each attempt loses the race: a rival publication commits before this one can.
            calls.append(rev)
            rival.transact(f'op-rival-{len(calls)}', {'n': len(calls)}, None,
                           lambda s, r: s.setdefault('standing_rules', {}).__setitem__(f'r{len(calls)}', {}) or {})
            state.setdefault('standing_rules', {})['mine'] = {'text': 'never saved'}
            return {}
        with mock.patch.object(postgres_store, 'WRITE_ATTEMPTS', 3), mock.patch.object(postgres_store.time, 'sleep'):
            with self.assertRaises(Conflict) as raised:
                self.core.store.transact('op-loser', {'tool': 'fixture_write'}, self.rev(), apply)
        self.assertIs(type(raised.exception), Conflict)  # The logged error category stays "Conflict".
        self.assertIn('Concurrent workspace publication', str(raised.exception))
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(set(calls)), 3)  # Every attempt ran on freshly loaded state.
        self.assertNotIn('mine', self.core.store.read()[1]['standing_rules'])
        self.assertIsNone(self.core.store.receipt('op-loser'))
        self.assert_gapless()

    def test_a_write_with_source_guards_is_not_run_again_after_a_race(self):
        guarded = self.core.store.sibling('evolution')
        guarded.source_guards = {'core': self.rev()}  # As Evolution pins Core evidence for one validation.
        rival = guarded.sibling('evolution')
        calls = []
        def apply(state, rev):
            calls.append(rev)
            rival.transact(f'op-rival-{len(calls)}', {}, None,
                           lambda s, r: s.setdefault('standing_rules', {}).__setitem__(f'r{len(calls)}', {}) or {})
            state.setdefault('standing_rules', {})['mine'] = {'text': 'never saved'}
            return {}
        with self.assertRaisesRegex(Conflict, 'Concurrent workspace publication') as raised:
            guarded.transact('op-guarded', {}, guarded.read()[0], apply)
        self.assertIs(type(raised.exception), Conflict)
        self.assertEqual(len(calls), 1)
        self.assertNotIn('mine', guarded.read()[1]['standing_rules'])

    def test_a_stale_identity_merge_is_refused_when_the_surviving_handle_changed(self):
        from test_evolution import owner_word
        note = self.source[0]
        survivor = self.core.capture_entity('op-ent-1', 'Fixture Shelf Owner', [note], self.rev())['result']['entity_id']
        merged = self.core.capture_entity('op-ent-2', 'Fixture Shelf Owner', [note], self.rev())['result']['entity_id']
        words = owner_word(self.core)
        yes = {**words, 'approval_sources': [s['source_id'] for s in words['approval_sources']]}
        answer = [{'entity_id': survivor, 'other_id': merged, 'answer': 'same'}]
        stale = self.rev()
        self.core.correct_entity('op-relabel', survivor, 'fixture correction', self.rev(), label='Fixture Shelf Shop')
        # The merge changes only the merged-away handle and a new decision, not the surviving handle:
        # per record it would pass, so confirm_identity keeps the whole-scope check.
        with self.assertRaisesRegex(Conflict, STALE_RETRY):
            self.core.confirm_identity('op-merge', answer, stale, basis='fixture answer', **yes)
        # Strict even when nothing it changes moved: an edit of an untouched handle from a stale revision.
        with self.assertRaisesRegex(Conflict, STALE_RETRY):
            self.core.correct_entity('op-stale-edit', merged, 'fixture correction', stale, label='Fixture Owner')
        merged_now = self.core.confirm_identity('op-merge-current', answer, self.rev(), basis='fixture answer', **yes)
        self.assertEqual(merged_now['result']['answers'][0]['status'], 'merged')
        self.assert_gapless()

    def assert_gapless(self):
        """Every publication has the next workspace sequence number, one event each, and each
        scope revision's parent is that scope's previous revision."""
        import psycopg
        with psycopg.connect(os.environ['GIZMO_TEST_PG_DSN']) as conn:
            conn.execute("SELECT set_config('gizmo.workspace', %s, false)", (self.workspace,))
            top = conn.execute('SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s', (self.workspace,)).fetchone()[0]
            rows = conn.execute('SELECT scope,revision,seq,parent FROM gizmo_pg_revisions WHERE workspace=%s AND seq>0 '
                                'ORDER BY seq', (self.workspace,)).fetchall()
            events = conn.execute('SELECT seq,scope,revision FROM gizmo_pg_events WHERE workspace=%s ORDER BY seq',
                                  (self.workspace,)).fetchall()
            heads = dict(conn.execute('SELECT scope,revision FROM gizmo_pg_revisions WHERE workspace=%s AND seq=0',
                                      (self.workspace,)).fetchall())
            current = dict(conn.execute('SELECT scope,revision FROM gizmo_pg_scopes WHERE workspace=%s',
                                        (self.workspace,)).fetchall())
        self.assertEqual([seq for _, _, seq, _ in rows], list(range(1, top + 1)))
        self.assertEqual(events, [(seq, scope, revision) for scope, revision, seq, _ in rows])
        for scope, revision, _, parent in rows:
            self.assertEqual(parent, heads[scope])
            heads[scope] = revision
        self.assertEqual(heads, current)


class RaceErrorTests(unittest.TestCase):
    """Race errors are plain Conflicts outside a write too: logs and retry policies key on the type name."""
    def test_snapshot_authorization_race_is_a_plain_conflict(self):
        from types import SimpleNamespace
        from postgres_store import PostgresSnapshot
        snapshot = PostgresSnapshot.__new__(PostgresSnapshot)
        snapshot._store = SimpleNamespace(root='synthetic-root', workspace='synthetic-workspace', guard_token=lambda: 2)
        snapshot._file_cache_token = 1
        with self.assertRaises(Conflict) as raised:
            snapshot._assert_cache_current()
        self.assertIs(type(raised.exception), Conflict)
        self.assertEqual(type(raised.exception).__name__, 'Conflict')


# Every operation that passes an expected_revision, by scope and payload name. Additive captures,
# Evolution worker writes and Work writes pass none. See the table in the pull request for #91.
PER_RECORD = {('core', 'update_task'), ('core', 'set_task_status')}
STRICT = {('core', name) for name in (
    'withdraw_input', 'withdraw_record', 'confirm_identity', 'record_identity_judgements', 'correct_entity',
    'correct_record', 'propose_operation', 'execute_operation', 'backfill_file_origins')} | {
    ('evolution', name) for name in (
        'bootstrap', 'update', 'correct', 'create_rule', 'remove_rule', 'answer_proposal', 'relabel', 'retire',
        'undo_change', 'nominate', 'enqueue', 'seal_batch', 'close_batch', 'requeue', 'review', 'rollback',
        'request_repair', 'rollback_repair', 'enqueue_identity', 'capture')}


def bare_store(scope='core', base='pg:base', state=None):
    """A PostgresStore with no database: loading returns state (empty by default) at revision base."""
    from postgres_store import PostgresStore
    store = PostgresStore.__new__(PostgresStore)
    store.scope, store.role, store.source_guards, store.workspace = scope, 'operator', None, 'synthetic-workspace'
    store._load_uncached = lambda: (base, base, dict(state or {}), {})
    return store


class Applied(Exception):
    """Raised by a test apply function: the write got past the revision check."""


class TransactRuleTests(unittest.TestCase):
    """The store's revision rules without a database."""
    def write(self, scope, name, revision):
        key = 'tool' if scope == 'core' else 'method'
        def apply(state, rev):
            raise Applied()
        return bare_store(scope).transact('op-fixture', {key: name}, revision, apply)

    def test_only_the_listed_operations_are_checked_per_record(self):
        import postgres_store
        self.assertEqual(set(postgres_store.PER_RECORD_OPERATIONS), PER_RECORD)
        self.assertFalse(PER_RECORD & STRICT)

    def test_every_strict_operation_refuses_a_stale_revision_before_it_runs(self):
        for scope, name in sorted(STRICT | {('core', 'unlisted_operation'), ('evolution', 'unlisted_operation')}):
            with self.subTest(scope=scope, operation=name):
                with self.assertRaisesRegex(Conflict, r'^Workspace revision changed\.$'):
                    self.write(scope, name, 'pg:stale')
                with self.assertRaises(Applied):  # The current revision is accepted.
                    self.write(scope, name, 'pg:base')

    TASKS = {'personal_tasks': {'task-1': {'title': 'Tidy shelf'}}}

    def task_write(self, name, revision, state=TASKS, **payload):
        def apply(state, rev):
            raise Applied()
        return bare_store(state=state).transact('op-fixture', {'tool': name, 'task_id': 'task-1', **payload},
                                                revision, apply)

    def test_task_operations_run_from_a_stale_revision_on_a_stored_task(self):
        for scope, name in sorted(PER_RECORD):
            with self.subTest(operation=name), self.assertRaises(Applied):
                self.task_write(name, 'pg:stale')

    def test_task_operations_read_their_task_and_its_tombstone(self):
        import postgres_store
        old = postgres_store.PostgresStore._flatten(self.TASKS)
        for scope, name in sorted(PER_RECORD):
            with self.subTest(operation=name):
                self.assertEqual(postgres_store.PER_RECORD_OPERATIONS[(scope, name)]({'task_id': 'task-1'}, old),
                                 {('personal_tasks', 'task-1'), ('withdrawn_records', 'task-1')})

    def test_task_writes_that_read_more_are_strict(self):
        cases = {'a task not stored (a legacy task derived from an observation)': dict(state={}),
                 'quoting priority evidence': dict(priority_evidence='fixture words'),
                 'quoting due-date evidence': dict(due_evidence='fixture words'),
                 'carrying an approval': dict(approved_by='ent-fixture')}
        for scope, name in sorted(PER_RECORD):
            for case, extra in cases.items():
                with self.subTest(operation=name, case=case), \
                        self.assertRaisesRegex(Conflict, r'^Workspace revision changed\.$'):
                    self.task_write(name, 'pg:stale', **extra)

    def test_a_write_carrying_an_approval_is_strict(self):
        for field, value in (('approval', 'explicit'), ('approval', 'proposed'), ('approved_by', 'ent-fixture'),
                             ('approval_sources', []), ('standing_rule', {})):
            with self.subTest(field=field), self.assertRaisesRegex(Conflict, r'^Workspace revision changed\.$'):
                self.task_write('update_task', 'pg:stale', **{field: value})

    def test_core_turns_a_bare_stale_refusal_into_one_that_says_how_to_retry(self):
        from core import Core
        core = Core.__new__(Core)
        core.writable, core.label = True, None
        for state, payload in (({}, {'tool': 'correct_entity'}), ({}, {'tool': 'update_task', 'task_id': 'task-1'})):
            core.store = bare_store(state=state)
            with self.subTest(payload=payload), self.assertRaisesRegex(Conflict, STALE_RETRY):
                core._write('op-fixture', payload, 'pg:stale', lambda state, rev: self.fail('A stale write ran'))
        # A per-record refusal that says what moved keeps its own message.
        from store import write_conflict
        core.store = bare_store()
        moved = 'Workspace revision changed: a record this write changes or reads was changed after expected_revision.'
        def refuse(*args):
            raise write_conflict(moved, per_record=True)
        core.store._transact_once = refuse
        with self.assertRaisesRegex(Conflict, '^' + moved.replace('.', r'\.') + '$'):
            core._write('op-fixture', {'tool': 'update_task'}, 'pg:stale', None)
        # A bare per-record refusal (a revision older than a purge) says how to retry too.
        def purged(*args):
            raise write_conflict('Workspace revision changed.', per_record=True)
        core.store._transact_once = purged
        with self.assertRaisesRegex(Conflict, STALE_RETRY):
            core._write('op-fixture', {'tool': 'update_task'}, 'pg:stale', None)

    def test_a_payload_without_an_operation_name_is_strict(self):
        with self.assertRaisesRegex(Conflict, 'Workspace revision changed'):
            bare_store().transact('op-fixture', ['not', 'a', 'dict'], 'pg:stale', lambda state, rev: {})

    # The retry loop, with _transact_once stubbed.
    def retrying(self, outcome, guarded=False):
        """Run transact where attempt n does outcome(n, progress); return (result or error, attempts, sleeps)."""
        from unittest import mock
        import postgres_store
        store = bare_store()
        store.source_guards = {'core': 'pg:pinned'} if guarded else None
        attempts, sleeps = [], []
        def once(operation_id, payload, expected_revision, apply, fingerprint, guard, progress):
            attempts.append(progress)
            return outcome(len(attempts), progress)
        store._transact_once = once
        with mock.patch.object(postgres_store.time, 'sleep', sleeps.append), \
                mock.patch.object(postgres_store.random, 'uniform', lambda low, high: high):
            try:
                result = store.transact('op-fixture', {'tool': 'update_task'}, 'pg:base', None)
            except Conflict as error:
                result = error
        return result, len(attempts), sleeps

    @staticmethod
    def race(after_apply=True):
        import postgres_store
        def outcome(n, progress):
            progress['applied'] = after_apply
            raise postgres_store._raced(f'Concurrent workspace publication {n}')
        return outcome

    def test_a_lost_race_is_retried_until_the_write_commits(self):
        def outcome(n, progress):
            if n < 3:
                return self.race()(n, progress)
            return {'revision': 'pg:new'}
        result, attempts, sleeps = self.retrying(outcome)
        self.assertEqual((result, attempts, len(sleeps)), ({'revision': 'pg:new'}, 3, 2))

    def test_other_conflicts_are_not_retried(self):
        def outcome(n, progress):
            raise Conflict('Workspace revision changed.')
        result, attempts, sleeps = self.retrying(outcome)
        self.assertEqual((str(result), attempts, sleeps), ('Workspace revision changed.', 1, []))

    def test_retries_stop_at_the_limit_with_a_plain_conflict_and_bounded_sleep(self):
        import postgres_store
        result, attempts, sleeps = self.retrying(self.race())
        self.assertEqual(attempts, postgres_store.WRITE_ATTEMPTS)
        self.assertIs(type(result), Conflict)
        self.assertFalse(hasattr(result, 'retry_on_fresh_state'))
        # Upper bound of the total sleep: what POSTGRES.md documents (about 4.6 s).
        self.assertEqual(len(sleeps), postgres_store.WRITE_ATTEMPTS - 1)
        self.assertLessEqual(sum(sleeps), 4.6)
        self.assertLessEqual(max(sleeps), 0.25)

    def test_a_guarded_write_is_not_run_again_after_its_apply_ran(self):
        result, attempts, _ = self.retrying(self.race(after_apply=True), guarded=True)
        self.assertEqual((type(result), attempts), (Conflict, 1))
        # A race found while loading, before apply ran, is retried for a guarded write too.
        result, attempts, _ = self.retrying(self.race(after_apply=False), guarded=True)
        self.assertEqual(attempts, 24)

    # _check_untouched against a fake connection holding a version history.
    def check(self, changes=(), removed=(), files=(), expected='pg:expected', versions=(), file_versions=(), purges=()):
        from types import SimpleNamespace
        revisions = {'pg:expected': 10}
        class FakeConnection:
            def execute(self, sql, params):
                if 'FROM gizmo_pg_revisions' in sql:
                    row = (revisions[params[2]],) if params[2] in revisions else None
                elif "kind='purge'" in sql:
                    row = (1,) if any(seq > params[1] for seq in purges) else None
                elif 'gizmo_pg_record_versions' in sql:
                    keys = set(zip(params[0], params[1]))
                    row = (1,) if any(key in keys and seq > params[4] for key, seq in versions) else None
                elif 'gizmo_pg_files' in sql:
                    row = (1,) if any(path in params[1] and seq > params[2] for path, seq in file_versions) else None
                else:
                    raise AssertionError(sql)
                return SimpleNamespace(fetchone=lambda: row)
        return bare_store()._check_untouched(FakeConnection(), expected, {key: {} for key in changes},
                                             set(removed), {path: b'' for path in files})

    def test_check_accepts_a_write_whose_records_did_not_move(self):
        task, other = ('personal_tasks', 'task-1'), ('personal_tasks', 'task-2')
        self.assertIsNone(self.check(changes=[task], versions=[(other, 11), (task, 10)]))

    def test_check_refuses_a_changed_or_deleted_record_moved_since(self):
        task = ('personal_tasks', 'task-1')
        for kind in ('changes', 'removed'):
            with self.subTest(kind=kind), self.assertRaisesRegex(Conflict, 'a record this write changes'):
                self.check(**{kind: [task]}, versions=[(task, 11)])

    def test_check_refuses_a_file_moved_since(self):
        with self.assertRaisesRegex(Conflict, 'a file this write changes'):
            self.check(files=['inputs/fixture.md'], file_versions=[('inputs/fixture.md', 12)])
        self.assertIsNone(self.check(files=['inputs/fixture.md'], file_versions=[('inputs/other.md', 12)]))

    def test_check_refuses_an_unknown_revision_and_one_older_than_a_purge(self):
        with self.assertRaisesRegex(Conflict, r'^Workspace revision changed\.$'):
            self.check(expected='pg:unknown')
        with self.assertRaisesRegex(Conflict, r'^Workspace revision changed\.$'):
            self.check(purges=[11])
        self.assertIsNone(self.check(purges=[9]))


if __name__=='__main__':unittest.main()
