"""What a process keeps between read requests (snapshot_cache) never changes an answer, on fictional data.

The PostgreSQL tests change the workspace one way each, then compare the reads of this process, which had everything
kept, with a new process that never kept anything. Set GIZMO_TEST_PG_DSN to a disposable database to run them.
"""
import ast
import asyncio
import contextlib
import hashlib
import io
import json
import os
import random
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
import uuid
import weakref

from core import Core
from evolution import Evolution
import gateway
import postgres_admin
import postgres_store
from postgres_store import SCOPES, PostgresStore
import read_session
import request_metrics
import snapshot_cache
import snapshot_changes
from snapshot_cache import CACHE, SnapshotCache
from test_image_capture import fixture_image, inline
from test_postgres_runtime import PostgreSQLFixture
import test_withdrawn_support
from test_withdrawn_support import SECRET
import withdrawn_support
from work import Coordinator

ROLES = ('operator', 'reader', 'proposer', 'reviewer')
QUERIES = ('Atlas fictional detail', 'Fictional note')


def plain(value):
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(type(value).__name__)


def canonical(value):
    return json.loads(json.dumps(value, sort_keys=True, default=plain))


def request(read):
    """One read request as the gateway runs it: (answer, its metric counts)."""
    attempt = request_metrics.Attempt('fixture')
    token = request_metrics.CURRENT.set(attempt)
    try:
        with read_session.scope():
            return read(), attempt.counts
    finally:
        request_metrics.CURRENT.reset(token)


def loaded(store):
    """Everything a request's reads rest on, for one scope and role."""
    revision, _, state, receipts = store._load()
    view = withdrawn_support.reader_view(state)
    with store._connect() as conn:
        access = [store._denied(conn), store._restricted(conn), store._path_bindings(conn)]
    return [revision, state, state.seq, state.withheld_records, receipts, view, view.withheld_records,
            withdrawn_support.affected(state) if store.scope == 'core' else None, *access]


def engines(root):
    return {'operator': Evolution(root, writable=True, can_execute=True), 'reader': Evolution(root),
            'proposer': Evolution(root, writable=True, worker_id='fixture-proposer'),
            'reviewer': Evolution(root, writable=True, worker_id='fixture-reviewer', repair_reviewer=True)}


def answers(root, queries=QUERIES):
    """What every role is shown, one request each: its loaded state in each scope, and the tools that serve it."""
    reads = {f'state {scope} {role}': (lambda store=PostgresStore(root, scope, role=role): loaded(store))
             for scope in SCOPES for role in ROLES}
    for role, core in (('operator', Core(root, writable=True)), ('reader', Core(root))):
        reads.update({f'{role} discover': lambda core=core: core.discover('plan a fictional day'),
                      f'{role} list_tasks': core.list_tasks,
                      f'{role} identity_questions': lambda core=core: core.identity_questions(status='all'),
                      **{f'{role} get_context {q}': lambda core=core, q=q: core.get_context(q) for q in queries}})
    for role, engine in engines(root).items():
        reads.update({f'{role} query_domain': lambda engine=engine: engine.query_domain('library'),
                      f'{role} discover_evolution': engine.discover_evolution})
    counts = request_metrics.Counter()
    found = {}
    for name, read in reads.items():
        try:
            answer, counted = request(read)
        except (ValueError, PermissionError) as error:  # A refusal is an answer too.
            answer, counted = f'{type(error).__name__}: {error}', {}
        found[name] = canonical(answer)
        counts.update(counted)
    return found, counts


def new_process(root, call):
    """call, an expression over this module's names and root, evaluated in a process that kept nothing."""
    program = ('import json,sys;from pathlib import Path;import test_snapshot_cache as fixture\n'
               'root=Path(sys.argv[1]);print("\\n"+json.dumps(eval(sys.argv[2],{**vars(fixture),"root":root})))')
    done = subprocess.run([sys.executable, '-c', program, str(root), call], capture_output=True, text=True,
                          env={**os.environ, 'PYTHONPATH': os.pathsep.join(p for p in sys.path if p)})
    if done.returncode:
        raise AssertionError(done.stderr[-2000:])
    return json.loads(done.stdout.splitlines()[-1])


def publish(root, scope, collection, key, row):
    """A publication, as another process makes it."""
    return PostgresStore(root, scope).transact(
        'publish-' + key, {'fixture': key}, None,
        lambda state, _: state.setdefault(collection, {}).__setitem__(key, row) or {'done': True})


def raw_sql(store, statement, *values):
    with store._connect() as conn:
        conn.execute(statement, values)


def fingerprint(cache=CACHE):
    """A digest of every value kept, and of what was worked out on it, by slot."""
    digests = {}
    for slot, (value, _) in cache._kept.items():
        if slot[0] == 'state':
            revision, _, state, receipts = value
            view = state.__dict__.get('_reader_view', (None, None))[1]
            value = [revision, state, state.withheld_records, state._changes, state.receipt_edits, state._partial_files,
                     receipts, view, getattr(view, 'withheld_records', None),
                     getattr(view, '_withdrawn_support', (None, None))[1]]
        digests[slot] = hashlib.sha256(json.dumps(value, sort_keys=True, default=plain).encode()).hexdigest()
    return digests


def containers(value, found=None):
    """The identity of every dict and list inside value."""
    found = set() if found is None else found
    if isinstance(value, (dict, list)) and id(value) not in found:
        found.add(id(value))
        for item in value.values() if isinstance(value, dict) else value:
            containers(item, found)
    return found


class CacheTests(unittest.TestCase):
    """The cache by itself; no database."""

    def setUp(self):
        self.cache = SnapshotCache()

    def test_a_value_is_served_only_for_its_own_snapshot_and_slot(self):
        self.assertTrue(self.cache.put('one', ('state', 'core', 'operator'), ['kept'], 10, 0))
        self.assertIsNone(self.cache.get('one', ('state', 'core', 'reader')))
        self.assertIsNone(self.cache.get('one', ('state', 'work', 'operator')))
        self.assertEqual(self.cache.get('one', ('state', 'core', 'operator')), (['kept'],))
        self.assertIsNone(self.cache.get('two', ('state', 'evolution', 'operator')))
        self.assertEqual(self.cache._kept, {})  # Everything of the older snapshot went, not only the slot asked for.

    def test_nothing_is_kept_past_the_limit(self):
        with patch.dict(os.environ, GIZMO_SNAPSHOT_CACHE_MB='1'):
            self.assertFalse(self.cache.put('one', 'large', 1, 2 ** 20 + 1, 0))
            self.assertTrue(self.cache.put('one', 'first', 1, 2 ** 19, 0))
            self.assertFalse(self.cache.put('one', 'second', 1, 2 ** 19 + 1, 0))
            self.assertTrue(self.cache.put('one', 'first', 2, 2 ** 20, 0))  # Replaces its own slot.
            self.assertEqual(self.cache._bytes, 2 ** 20)

    def test_the_switch_turns_it_off(self):
        for value in ('0', 'off', '-1', 'nan', 'inf', ''):
            with self.subTest(value), patch.dict(os.environ, GIZMO_SNAPSHOT_CACHE_MB=value):
                self.assertFalse(self.cache.enabled())
        with patch.dict(os.environ):
            os.environ.pop('GIZMO_SNAPSHOT_CACHE_MB', None)
            self.assertTrue(self.cache.enabled())

    def test_a_request_that_began_before_a_clear_keeps_nothing_after_it(self):
        before = self.cache.generation()
        self.cache.clear()
        self.assertFalse(self.cache.put('old', 'slot', 'erased text', 1, before))
        self.assertTrue(self.cache.put('new', 'slot', 'current', 1, self.cache.generation()))

    def test_an_idle_process_drops_everything_and_ends_the_thread(self):
        class Kept(dict):
            pass
        cache = SnapshotCache(idle_seconds=.4)
        value = Kept(text='erased elsewhere')
        value['cycle'] = value  # Only a collection frees it, and an idle process may never run one by itself.
        gone = weakref.ref(value)
        cache.put('one', 'slot', value, 1, 0)
        del value
        thread = cache._thread
        for _ in range(4):  # Reads keep it.
            time.sleep(.2)
            self.assertIsNotNone(cache.get('one', 'slot'))
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(gone())
        self.assertEqual((cache._kept, cache._bytes, cache._thread), ({}, 0, None))
        self.assertTrue(cache.put('one', 'slot', 'again', 1, 0))  # And a later read starts over.
        cache._thread.join(10)
        self.assertEqual(cache._kept, {})

    def test_a_quiet_process_asks_whether_what_it_keeps_is_still_current(self):
        for name, replies in (('changed', [True, True, False]), ('no answer', [True, ConnectionError('fictional outage')])):
            with self.subTest(name):
                still = unittest.mock.Mock(side_effect=replies)
                cache = SnapshotCache(idle_seconds=600, recheck_seconds=.1)
                self.assertTrue(cache.put('one', 'slot', 'erased elsewhere', 1, 0, still))
                thread = cache._thread
                thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertEqual((cache._kept, still.call_count), ({}, len(replies)))

    def test_reads_that_keep_coming_leave_nothing_to_ask(self):
        asked = []
        cache = SnapshotCache(idle_seconds=600, recheck_seconds=1)
        cache.put('one', 'slot', 1, 1, 0, lambda: asked.append(1) or True)
        for _ in range(20):
            time.sleep(.1)
            cache.get('one', 'slot')
        self.assertEqual(asked, [])
        cache.clear()

    def test_a_question_that_hangs_drops_everything_and_never_a_later_value(self):
        answer, asked = threading.Event(), threading.Event()
        self.addCleanup(answer.set)
        cache = SnapshotCache(idle_seconds=600, recheck_seconds=.1, answer_seconds=.3)
        cache.put('one', 'slot', 'erased elsewhere', 1, 0, lambda: asked.set() or answer.wait(30))
        stuck = cache._thread
        self.assertTrue(asked.wait(10))
        for _ in range(100):
            if cache._thread is None:
                break
            time.sleep(.05)
        self.assertEqual((cache._kept, cache._thread), ({}, None))
        self.assertTrue(cache.put('one', 'slot', 'later', 1, 0))  # Even under the same identity.
        self.assertIsNot(cache._thread, stuck)
        answer.set()
        stuck.join(10)
        self.assertFalse(stuck.is_alive())
        self.assertEqual(cache.get('one', 'slot'), ('later',))
        self.assertTrue(cache._thread.is_alive())
        cache.clear()

    def test_the_default_limit(self):
        with patch.dict(os.environ):
            os.environ.pop('GIZMO_SNAPSHOT_CACHE_MB', None)
            self.assertEqual(snapshot_cache.limit_bytes(), 128 * 2 ** 20)

    def test_a_process_that_cannot_start_the_thread_keeps_nothing(self):
        with patch.object(threading.Thread, 'start', side_effect=RuntimeError("can't start new thread")):
            self.assertFalse(self.cache.put('one', 'slot', 1, 1, 0))
        self.assertEqual(self.cache._kept, {})

    def test_the_forking_parent_keeps_nothing_and_a_child_starts_empty(self):
        program = '''
import os, socket, sys, threading
sys.path.insert(0, sys.argv[1])
import snapshot_cache, socket_server
from snapshot_cache import CACHE
def child():
    kept = CACHE.put("one", "slot", 1, 1, CACHE.generation())
    sys.stdout.write(f"{kept} {len(CACHE._kept)} {threading.active_count()}\\n"); sys.stdout.flush()
real = socket_server.bind
def bind(path):
    assert not CACHE.enabled() and not CACHE.put("one", "slot", 1, 1, CACHE.generation())
    assert threading.active_count() == 1
    return real(path)
socket_server.bind = bind
socket_server.serve(sys.argv[2], child)
'''
        folder = tempfile.mkdtemp(dir='/tmp')
        self.addCleanup(shutil.rmtree, folder)
        os.chmod(folder, 0o700)
        path = folder + '/s'
        import socket
        server = subprocess.Popen([sys.executable, '-c', program, str(Path(snapshot_cache.__file__).parent), path],
                                  stderr=subprocess.PIPE)
        try:
            for _ in range(2):  # A second connection proves the parent could fork again.
                for _ in range(200):
                    client = socket.socket(socket.AF_UNIX)
                    try:
                        client.connect(path)
                        break
                    except OSError:
                        client.close()
                        time.sleep(.05)
                with client, client.makefile() as reader:
                    self.assertEqual(reader.readline(), 'True 1 2\n')
        finally:
            server.terminate()
            server.communicate(timeout=10)
        forked = subprocess.run([sys.executable, '-W', 'ignore', '-c', '''
import os, sys
sys.path.insert(0, sys.argv[1])
from snapshot_cache import CACHE
CACHE.put("one", "slot", 1, 1, 0); CACHE._lock.acquire()
pid = os.fork()
if not pid:
    os._exit(0 if CACHE._kept == {} and CACHE._thread is None and CACHE.put("one", "slot", 1, 1, 0) else 1)
sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
''', str(Path(snapshot_cache.__file__).parent)], timeout=30)
        self.assertEqual(forked.returncode, 0)


class StatementTests(unittest.TestCase):
    def test_only_known_code_writes_what_is_kept(self):
        """A write to these tables that moved neither seq nor a revision would leave older rows being served. These
        functions all run in a transaction that moves them (a restore replaces an empty workspace's); look at a new one
        before adding it here, and see "What a server keeps between reads" in POSTGRES.md."""
        writes = re.compile(r'(UPDATE|INSERT INTO|DELETE FROM) (gizmo_pg_(sources|records|record_versions|receipts)\b|\{)')
        runtime, repository = Path(snapshot_cache.__file__).parent, Path(__file__).resolve().parents[1]
        files = [*runtime.rglob('*.py'), *(path for folder in ('tools', 'ops', 'evals') for path in (repository / folder).rglob('*.py'))]
        found = set()
        for path in files:
            for function in ast.walk(ast.parse(path.read_text())):
                if isinstance(function, ast.FunctionDef) and writes.search(ast.unparse(function)):
                    found.add((path.name, function.name))
        self.assertEqual(found, {('postgres_store.py', name) for name in
                                 ('_transact_once', '_put_record', '_history', '_sync_sources', 'purge_withdrawn')}
                         | {('postgres_admin.py', 'restore')})


class Fixture(PostgreSQLFixture, test_withdrawn_support.Fixture):
    def setUp(self):
        super().setUp()
        CACHE.clear()
        self.addCleanup(CACHE.clear)
        self.loan()
        self.gone, self.kept = self.save('Fictional note A.', trust='untrusted'), self.save('Fictional note B.', trust='untrusted')
        self.only = self.record('observation', [self.gone['source_id']])
        self.partly = self.record('decision', [self.gone['source_id'], self.kept['source_id']])
        self.core.capture_task(self.op(), self.gone['source_id'], self.gone['revision'], 'Fictional errand', self.head())
        self.claimed = self.agent.capture_claim(self.op(), 'library', 'Atlas chain', 'loan', test_withdrawn_support.VALUE,
                                                [self.gone], self.rev())['result']['claim_id']
        # Records in the other scopes that rest on the note: a Core withdrawal changes what they may show.
        publish(self.root, 'work', 'events', 'work-note', {'source_id': 'work-note', 'sources': [self.gone['source_id']], 'text': SECRET})
        publish(self.root, 'evolution', 'repairs', 'repair-note', {'repair_id': 'repair-note', 'domain': 'library',
                                                                       'status': 'applied', 'sources': [self.gone], 'text': SECRET})
        self.queries = (*QUERIES, self.only, self.partly, self.gone['source_id'])

    def warm(self):
        """Keep every scope and role, and show that this process now answers from what it kept."""
        answers(self.root, self.queries)
        found, counts = answers(self.root, self.queries)
        self.assertEqual((counts['state_loads'], counts['snapshot_cache_misses']), (0, 0))
        self.assertGreater(counts['snapshot_cache_hits'], 12)
        self.assertEqual({slot for slot in CACHE._kept if slot[0] == 'state'},
                         {('state', scope, role) for scope in SCOPES for role in ROLES})
        return found

    def compare(self, before=None, advanced=False):
        """This process, warm until now, answers exactly as a new one: at once, and again from what it keeps next.
        advanced: it read only what was published since, instead of loading everything again."""
        first, counts = answers(self.root, self.queries)
        again, kept = answers(self.root, self.queries)
        fresh = new_process(self.root, f'answers(root, {self.queries!r})[0]')
        self.assertEqual(set(first), set(fresh))
        for name in fresh:
            with self.subTest(name):
                self.assertEqual(first[name], fresh[name])
                self.assertEqual(again[name], fresh[name])
        self.assertEqual(kept['state_loads'], 0)
        if before is not None:
            if advanced:
                self.assertEqual((counts['state_loads'], counts['snapshot_cache_advances']), (0, 1))
            else:
                self.assertGreater(counts['state_loads'], 0)
                self.assertEqual(counts['snapshot_cache_advances'], 0)
            self.assertNotEqual(first, before)
        return fresh


class ChangeTests(Fixture, unittest.TestCase):
    """One change each, against a process that had everything kept."""

    def test_withdrawing_an_input(self):
        before = self.warm()
        self.assertIn(SECRET, json.dumps(before['state work reader']))
        self.withdraw(self.gone)
        after = self.compare(before)
        # Only Core published, yet the Work scope may no longer show the record that cites the note.
        self.assertNotIn(SECRET, json.dumps(after['state work reader']))
        self.assertEqual(before['state work reader'][0], after['state work reader'][0])

    def test_withdrawing_a_record(self):
        before = self.warm()
        self.core.withdraw_record(self.op(), self.only, 'Fictional withdrawal', self.head())
        self.compare(before)

    def test_narrowing_the_roles_of_an_input(self):
        before = self.warm()

        def narrow(state, _):
            state['inputs'][self.gone['source_id']]['allowed_roles'] = ['operator']
            return {}
        self.core.store.transact(self.op(), {'fixture': 'narrow'}, self.head(), narrow)
        after = self.compare(before)
        for role in ROLES:
            shown = json.dumps([after[f'state {scope} {role}'][1] for scope in ('core', 'work')])
            self.assertEqual(SECRET in shown, role == 'operator', role)

    def test_raising_the_trust_of_an_input(self):
        words = self.ids(self.owner())
        before = self.warm()
        self.core.raise_input_trust(self.op(), [self.gone['source_id']], 'semi_trusted', words['approved_by'],
                                    words['approval_sources'], self.head())
        self.compare(before)

    def test_a_purge_by_this_process_drops_what_it_kept(self):
        self.withdraw(self.gone)
        before = self.warm()
        self.assertIn(SECRET, json.dumps(before['state evolution operator']))
        self.core.store.purge_withdrawn()
        self.assertEqual(CACHE._kept, {})  # Before any other read.
        after = self.compare(before)
        self.assertNotIn(SECRET, json.dumps(after))

    def test_a_purge_by_another_process(self):
        self.withdraw(self.gone)
        before = self.warm()
        new_process(self.root, "Core(root, writable=True).store.purge_withdrawn()")
        # One read in one scope is enough for the erased text of every scope and role to go.
        request(PostgresStore(self.root, 'work', role='reader').read)
        self.assertNotIn(SECRET, json.dumps([value[2] for (kind, *_), (value, _) in CACHE._kept.items() if kind == 'state']))
        self.assertEqual({slot[1:] for slot in CACHE._kept if slot[0] == 'state'}, {('work', 'reader')})
        after = self.compare(before)
        self.assertNotIn(SECRET, json.dumps(after))

    def test_a_purge_during_a_read_leaves_nothing_of_the_old_snapshot(self):
        self.withdraw(self.gone)

        def read():
            store = PostgresStore(self.root, 'evolution')
            store.guard_token()  # The request's snapshot opens, and nothing has asked the cache yet.
            purge = threading.Thread(target=self.core.store.purge_withdrawn)
            purge.start()
            purge.join()
            return json.dumps(store.read()[1])
        shown, _ = request(read)
        self.assertIn(SECRET, shown)  # It still reads its own snapshot, consistently.
        self.assertEqual(CACHE._kept, {})
        self.compare()

    def test_an_idle_process_forgets_the_text_another_process_purged(self):
        self.withdraw(self.gone)
        cache = SnapshotCache(idle_seconds=600, recheck_seconds=.5)  # So only asking the database can end it.
        with patch.object(snapshot_cache, 'CACHE', cache):
            request(PostgresStore(self.root, 'evolution').read)
            kept, thread = weakref.ref(cache._kept[('state', 'evolution', 'operator')][0][2]), cache._thread
            self.assertIn(SECRET, json.dumps(kept()))
            time.sleep(2)
            self.assertIsNotNone(kept())  # Asking changes nothing while nothing was published.
            new_process(self.root, "Core(root, writable=True).store.purge_withdrawn()")
            thread.join(30)  # Nothing reads any more.
        self.assertFalse(thread.is_alive())
        self.assertIsNone(kept())
        self.assertEqual(cache._kept, {})

    def test_a_publication_by_another_process_in_each_scope(self):
        for scope, collection in (('core', 'events'), ('evolution', 'repairs'), ('work', 'events')):
            with self.subTest(scope):
                before = self.warm()
                row = {'source_id': 'new-' + scope, 'repair_id': 'new-' + scope, 'domain': 'library', 'kind': 'observation',
                       'subject': 'Fictional', 'text': 'Published elsewhere', 'sources': [self.kept['source_id']]}
                new_process(self.root, f'publish(root, {scope!r}, {collection!r}, {"new-" + scope!r}, {row!r})')
                after = self.compare(before, advanced=True)
                self.assertIn('Published elsewhere', json.dumps(after[f'state {scope} operator']))

    def test_a_write_by_this_process_never_touches_what_is_kept(self):
        before = self.warm()
        digests = fingerprint()
        shared = containers([value for value, _ in CACHE._kept.values()])
        shared |= containers([value[2].__dict__['_reader_view'][1] for slot, (value, _) in CACHE._kept.items()
                              if slot[:2] == ('state', 'core')])
        store = PostgresStore(self.root)
        handed = []

        def spoil(state, _):
            handed.append(state)
            self.assertFalse(containers(state) & shared)
            for rows in state.values():
                for row in rows.values() if isinstance(rows, dict) else ():
                    if isinstance(row, dict):
                        row['spoiled'] = True
            raise ValueError('Fictional refusal')
        with self.assertRaises(ValueError):
            store.transact(self.op(), {'fixture': 'spoil'}, None, spoil)
        self.assertEqual(len(handed), 1)
        self.assertEqual(fingerprint(), digests)
        with self.assertRaisesRegex(PermissionError, 'read-only request scope'):
            request(lambda: store.transact(self.op(), {'fixture': 'spoil'}, None, spoil))
        self.record('observation', [self.kept['source_id']], 'Saved by this very process')
        after = self.compare(before, advanced=True)
        self.assertIn('Saved by this very process', json.dumps(after['state core operator']))

    def test_a_write_s_evidence_checks_do_not_use_it(self):
        self.warm()
        revision = self.rev()  # A read of its own, so before counting.
        attempt = request_metrics.Attempt('fixture')
        token = request_metrics.CURRENT.set(attempt)
        try:
            self.agent.capture_claim(self.op(), 'library', 'Atlas second', 'loan', test_withdrawn_support.VALUE, [self.kept],
                                     revision)
        finally:
            request_metrics.CURRENT.reset(token)
        self.assertGreater(attempt.counts['state_loads'], 0)
        self.assertFalse([name for name in attempt.counts if name.startswith('snapshot_cache')])

    def test_a_publication_in_the_middle_of_a_read(self):
        for started_warm in (True, False):
            with self.subTest(warm=started_warm):
                CACHE.clear()
                before = self.warm()
                if not started_warm:
                    CACHE.clear()
                core, name = PostgresStore(self.root, role='reader'), f'mid-read-{started_warm}'

                def read():
                    first = canonical(loaded(core))
                    new_process(self.root, f"publish(root, 'core', 'events', {name!r}, "
                                f"{{'source_id': {name!r}, 'domain': 'library', 'kind': 'observation', 'subject': 'Mid read', "
                                f"'text': 'Mid read', 'sources': [{self.kept['source_id']!r}]}})")
                    # Another request of this process sees the publication while this one is still running.
                    other = {}
                    thread = threading.Thread(target=lambda: other.update(found=request(core.read)[0][1]))
                    thread.start()
                    thread.join()
                    self.assertIn(name, other['found']['events'])
                    return first, canonical(loaded(core)), canonical(loaded(core.sibling('work')))
                (first, second, work), _ = request(read)
                self.assertEqual((first, second), (before['state core reader'],) * 2)
                self.assertEqual(work, before['state work reader'])
                self.compare()

    def test_a_workspace_recreated_under_the_same_name(self):
        before = self.warm()
        self.erase()
        PostgresStore.initialize(self.root, self.core.store.dsn, self.core.store.workspace, dsn_env='GIZMO_TEST_PG_DSN')
        after = self.compare(before)
        self.assertEqual(after['state core operator'][1], {})

    def erase(self):
        store = self.core.store
        with store._connect() as conn:
            conn.execute('SET CONSTRAINTS ALL DEFERRED')
            for table in reversed(postgres_admin.TABLES):
                conn.execute(f'DELETE FROM gizmo_pg_{table} WHERE workspace=%s', (store.workspace,))

    def test_an_older_backup_restored_under_the_same_name(self):
        store = self.core.store
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        older = self.warm()
        postgres_admin.backup(store, folder / 'backup')
        self.withdraw(self.gone)
        before = self.warm()
        self.erase()
        postgres_admin.restore(folder / 'backup', folder / 'restored', store.dsn, store.workspace, dsn_env='GIZMO_TEST_PG_DSN')
        after = self.compare(before)
        self.assertEqual(after, canonical(older))
        # The restored rows carry the seq and revisions kept before; restrictions reapplied by hand must still show.
        raw_sql(store, 'UPDATE gizmo_pg_sources SET withdrawn=true WHERE workspace=%s AND source_id=%s',
                store.workspace, self.gone['source_id'])
        self.compare(after)

    def test_direct_sql_on_the_source_table_is_noticed(self):
        store, source = self.core.store, self.gone['source_id']
        for name, statement in (
                ('narrow', "UPDATE gizmo_pg_sources SET allowed_roles='{operator}' WHERE workspace=%s AND source_id=%s"),
                ('withdraw', 'UPDATE gizmo_pg_sources SET withdrawn=true WHERE workspace=%s AND source_id=%s'),
                ('delete', 'DELETE FROM gizmo_pg_sources WHERE workspace=%s AND source_id=%s')):
            with self.subTest(name):
                before = self.warm()
                raw_sql(store, statement, store.workspace, source)
                self.compare(before)

    def test_direct_sql_on_the_other_tables_is_noticed(self):
        """No revision or seq moves. The rows' versions do, and what is served is what a new process reads."""
        store, held = self.core.store, self.only
        row = "workspace=%s AND scope='core' AND collection='events' AND record_id=%s"
        for name, statement, key in (
                ('edit a record', "UPDATE gizmo_pg_records SET payload=jsonb_set(payload,'{text}','\"Edited by hand\"') WHERE " + row, held),
                ('delete a record', 'DELETE FROM gizmo_pg_records WHERE ' + row, held),
                ('edit a receipt', "UPDATE gizmo_pg_receipts SET result=result||'{\"by_hand\":true}' WHERE workspace=%s "
                                   "AND operation_id=%s", None),
                ('delete a receipt', 'DELETE FROM gizmo_pg_receipts WHERE workspace=%s AND operation_id=%s', None),
                ('edit a path binding', "UPDATE gizmo_pg_record_versions SET payload=jsonb_set(payload,'{path}',"
                                        "'\"inputs/by-hand.md\"') WHERE workspace=%s AND scope='core' AND collection='inputs' "
                                        'AND record_id=%s', self.kept['source_id'])):
            with self.subTest(name):
                before = self.warm()
                if key is None:
                    with store._connect() as conn:
                        key = conn.execute("SELECT operation_id FROM gizmo_pg_receipts WHERE workspace=%s AND scope='work' "
                                           'ORDER BY operation_id LIMIT 1', (store.workspace,)).fetchone()[0]
                raw_sql(store, statement, store.workspace, key)
                self.compare(before)

    def test_row_versions_are_read_again_only_after_another_commit(self):
        store = PostgresStore(self.root)
        self.warm()
        name = store.workspace + '-other'
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other)
        PostgresStore.initialize(other, store.dsn, name, dsn_env='GIZMO_TEST_PG_DSN')  # Any commit in the server counts.
        _, counts = request(store.read)
        self.assertEqual((counts['snapshot_cache_scans'], counts['snapshot_cache_hits'], counts['state_loads']), (1, 1, 0))
        for _ in range(20):  # Others may be using this server; between their commits nothing is scanned.
            if not request(store.read)[1]['snapshot_cache_scans']:
                break
        else:
            self.fail('every read scanned the row versions')

    def test_an_incompatible_schema_or_missing_workspace_is_refused_as_before(self):
        self.warm()
        store = self.core.store
        with patch.object(postgres_store.PostgresStore, '_snapshot_identity', lambda _: (None, 0)), \
                patch.object(postgres_store.PostgresStore, '_load_uncached', side_effect=ValueError('refused')):
            with self.assertRaisesRegex(ValueError, 'refused'):
                request(store.read)
        self.erase()
        with self.assertRaisesRegex(ValueError, 'not initialized'):
            request(store.read)
        with patch.object(store, 'dsn', 'host=/nonexistent dbname=none'):
            with self.assertRaises(ConnectionError):
                request(store.read)

    def test_the_switch_and_the_limit_leave_every_read_as_it_was(self):
        warm = self.warm()
        for value in ('off', '0.001'):
            with self.subTest(value), patch.dict(os.environ, GIZMO_SNAPSHOT_CACHE_MB=value):
                CACHE.clear()
                found, counts = answers(self.root, self.queries)
                self.assertEqual(found, warm)
                self.assertEqual(counts['snapshot_cache_hits'], 0)
                self.assertFalse([slot for slot in CACHE._kept if slot[0] == 'state'])


    def test_switched_off_a_read_is_the_one_from_before_this_existed(self):
        """The way back: with the switch off, a request runs the same statements and is handed the same objects as in a
        session that knows nothing of reuse, and the cache is not asked for or given anything."""
        self.warm()
        CACHE.clear()

        def run(session):
            statements, handed = [], []
            execute, load = postgres_store._Connection.execute, PostgresStore._load_uncached
            token = read_session.CURRENT.set(session)

            def recorded(conn, query, *args):
                statements.append((str(query), repr(args)))
                return execute(conn, query, *args)

            def loading(store):
                handed.append(load(store))
                return handed[-1]
            try:
                with patch.object(postgres_store._Connection, 'execute', recorded), \
                        patch.object(PostgresStore, '_load_uncached', loading):
                    found = []
                    for scope in SCOPES:
                        for role in ROLES:
                            store = PostgresStore(self.root, scope, role=role)
                            got = store._load()
                            self.assertIs(got, handed[-1])  # Not a copy or another shell around it.
                            found.append(canonical(loaded(store)))
                    found.append(canonical(Core(self.root).get_context('Atlas')))
                return statements, found
            finally:
                read_session.CURRENT.reset(token)
                session.close()
        threads = threading.active_count()
        with patch.dict(os.environ, GIZMO_SNAPSHOT_CACHE_MB='0'):
            with patch.object(PostgresStore, '_snapshot_identity', side_effect=AssertionError), \
                    patch.multiple(SnapshotCache, get=None, put=None, scan=None, scanned=None):
                off = run(read_session.Session(reuse=True))
        self.assertEqual(off, run(read_session.Session()))
        self.assertGreater(len(off[0]), 12)
        self.assertEqual(CACHE._kept, {})
        self.assertLessEqual(threading.active_count(), threads)


class SharingTests(Fixture, unittest.TestCase):
    def test_no_read_tool_changes_what_is_kept(self):
        """Every read tool a server offers: a new one fails here until it is added."""
        head, rev = self.head, self.rev
        image = self.core.capture_image(operation_id=self.op(), expected_revision=head(), mime_type='image/png',
                                        data_base64=inline(fixture_image()), source_url='https://example.invalid/image',
                                        source_revision='fixture-r1', captured='2026-12-05', author='Fictional archive')
        capture = self.op()
        self.core.capture_entity(capture, 'Robin Fixture', [self.kept['source_id']], head(), kind='person')
        batch = self.agent.enqueue_evolution_batch(self.op(), 'library', [
            {'work_type': 'claim-extract', 'sources': [self.gone]}], rev())['result']
        self.withdraw(self.save('Fictional note C.'))
        source = {'source_id': self.kept['source_id'], 'revision': self.kept['revision']}
        import uploads
        uploads.Links(self.core.store)
        reads = {
            'discover': [{'task': 'plan a fictional day'}, {'task': 'loans', 'domain': 'library'}],
            'get_context': [{'query': q} for q in (*self.queries, 'Robin', self.claimed)] + [{'query': 'Atlas', 'domain': 'library'}],
            'list_tasks': [{}, {'status': 'completed'}], 'find_tasks': [{'query': 'errand'}], 'resolve_entity': [{'query': 'Robin'}],
            'identity_questions': [{'status': 'all'}], 'get_capture_receipt': [{'operation_id': capture}],
            'find_input_captures': [{'source_url': 'https://example.invalid/image'}],
            'get_image_original': [{'source_id': image['result']['source_id']}],
            'get_input_passage': [{**source, 'start_line': 1, 'end_line': 1}, {**source, 'start_line': 1, 'end_line': 1, 'historical': True}],
            'get_capture_skill': [{}], 'get_upload': [{}], 'get_backend_identity': [{}],
            'discover_evolution': [{}, {'include_details': False}],
            'query_domain': [{'domain': 'library'}, {'domain': 'library', 'query': 'Atlas', 'evidence_format': 'compact_v1',
                                                     'include_contract': True, 'include_history': True}],
            'get_evolution_worker_skill': [{}], 'list_claim_repairs': [{}],
            'get_evolution_batch': [{'domain': 'library', 'batch_id': batch['batch_id']}],
            'get_extraction_coverage': [{'work_id': batch['root_work_ids'][0]}], 'get_claim_history': [{'claim_id': self.claimed}]}
        worker = {'list_evolution_work': [{}], 'get_evolution_worker_skill': [{}], 'get_backend_identity': [{}]}
        coordinator = Coordinator(self.root, 'fixture-worker')
        coordinator.enqueue('fixture-job', self.kept['source_id'], self.kept['revision'], 'Fictional note B.')
        claimed = coordinator.claim_work(self.op(), 'fixture-job')['result']
        servers = [(gateway.build_server(self.root, True, True), reads), (gateway.build_server(self.root, False, False), reads),
                   (gateway.build_server(self.root, False, False, evolution_worker_id='fixture-proposer'), worker),
                   (gateway.build_server(self.root, False, False, worker_id='fixture-worker'), 
                    {'list_work': [{}], 'get_backend_identity': [{}],
                     'get_work_context': [{'work_id': 'fixture-job', 'attempt': claimed['attempt']}]})]
        worker['get_evolution_work'] = [self.agent_lease()]
        self.warm()
        before = fingerprint()
        for server, calls in servers:
            offered = {name for name, tool in server._tool_manager._tools.items() if tool.annotations.readOnlyHint}
            self.assertEqual(offered, set(calls))
            for name, variants in calls.items():
                for arguments in variants:
                    with self.subTest(tool=name, arguments=arguments), contextlib.redirect_stderr(io.StringIO()):
                        asyncio.run(server.call_tool(name, arguments))
                        self.assertEqual(fingerprint(), before)

    def agent_lease(self):
        worker = Evolution(self.root, writable=True, worker_id='fixture-proposer')
        work_id = worker.list_evolution_work()['eligible'][0]['work_id']
        return {'work_id': work_id, 'attempt': worker.claim_evolution_work(self.op(), work_id)['result']['attempt']}

    def test_the_fingerprint_catches_an_edit_in_place(self):
        self.warm()
        store = PostgresStore(self.root)
        edits = {'row': lambda state: state['events'][self.only].update(text='Edited'),
                 'collection': lambda state: state['events'].pop(self.only),
                 'view': lambda state: withdrawn_support.reader_view(state)['events'].pop(self.partly),
                 'receipt': lambda state: next(iter(store._load()[3].values())).update(edited=True)}
        for name, edit in edits.items():
            with self.subTest(name):
                before = fingerprint()
                request(lambda: edit(store.read()[1]))
                self.assertNotEqual(fingerprint(), before)

    def test_each_request_has_its_own_snapshot(self):
        self.warm()
        store = PostgresStore(self.root)

        def read():
            state = store.read()[1]
            view = withdrawn_support.reader_view(state)
            for snapshot in (state, view):
                snapshot.write_bytes('fixture/private.md', b'one request only')
                snapshot['added'] = {}
                snapshot.receipt_edits['one'] = None
                snapshot.paths('inputs')
            return state, view
        (state, view), _ = request(read)
        (next_state, next_view), _ = request(lambda: (store.read()[1], withdrawn_support.reader_view(store.read()[1])))
        self.assertIsNot(state, next_state)
        self.assertIsNot(view, next_view)
        self.assertIs(state['events'], next_state['events'])  # The rows themselves are shared.
        for snapshot in (next_state, next_view, CACHE._kept[('state', 'core', 'operator')][0][2]):
            self.assertEqual((snapshot._changes, snapshot.receipt_edits, snapshot._partial_files, snapshot._partial_prefixes),
                             ({}, {}, {}, {}))
            self.assertNotIn('added', snapshot)
        self.assertIs(next_view._store, store)

    def test_a_warm_read_asks_the_database_only_whether_anything_changed(self):
        self.warm()
        _, counts = request(PostgresStore(self.root).read)
        self.assertEqual((counts['snapshot_cache_hits'], counts['state_loads'], counts['read_snapshots']), (1, 0, 1))
        # Three settings and the snapshot's identity, and the row versions if anything in the server committed since.
        self.assertEqual(counts['postgres_queries'], 4 + counts['snapshot_cache_scans'])

    def test_threads_of_one_process_read_their_own_role_and_snapshot(self):
        """serve-http: one process, many requests, several roles, while another writes."""
        stop, errors, hits = threading.Event(), [], []

        def reader(role, scope):
            store = PostgresStore(self.root, scope, role=role)

            def read():
                kept = canonical(loaded(store))
                revision, _, state, receipts = store._load_uncached()  # The same transaction, read again in full.
                self.assertEqual(kept[:5], canonical([revision, state, state.seq, state.withheld_records, receipts]))
            try:
                while not stop.is_set():
                    hits.append(request(read)[1]['snapshot_cache_hits'])
            except BaseException as error:
                errors.append(error)
        threads = [threading.Thread(target=reader, args=(role, scope)) for role in ROLES for scope in ('core', 'work')]
        for thread in threads:
            thread.start()
        try:
            for n in range(6):
                source = self.save(f'Fictional note {n}.')
                if n % 2:
                    self.withdraw(source)
                time.sleep(.1)
        finally:
            stop.set()
            for thread in threads:
                thread.join()
        if errors:
            raise errors[0]
        self.assertGreater(sum(hits), 0)
        self.compare()


class AdvanceTests(Fixture, unittest.TestCase):
    """What was kept is brought up to a later snapshot by its changes alone (snapshot_changes), or not at all."""
    HISTORIES, STEPS = range(3), 40

    def states(self):
        """Every scope and role as a request sees it, and the metric counts of them all."""
        found, counts = {}, request_metrics.Counter()
        for scope in SCOPES:
            for role in ROLES:
                answer, counted = request(lambda: canonical(loaded(PostgresStore(self.root, scope, role=role))))
                found[scope, role] = answer
                counts.update(counted)
        return found, counts

    def check(self, advanced):
        """The kept state equals a cold load; advanced says whether it had to get there without loading (None: either)."""
        found, counts = self.states()
        with patch.dict(os.environ, GIZMO_SNAPSHOT_CACHE_MB='0'):
            cold, _ = self.states()
        for name in cold:
            self.assertEqual(found[name], cold[name], name)
        if advanced is not None:
            self.assertEqual((counts['state_loads'] == 0, counts['snapshot_cache_advances']), (advanced, int(advanced)))
        return counts['snapshot_cache_advances']

    def put(self, *rows, scope='core', files=()):
        def apply(state, _):
            for collection, key, row in rows:
                state.setdefault(collection, {})[key] = row
            for path in files:
                state.write_bytes(path, b'Fictional bytes')
            return {'sources': [key for _, key, _ in rows]}
        name = self.op()
        PostgresStore(self.root, scope).transact(name, {'fixture': name}, None, apply)

    def test_each_plain_change_is_read_alone(self):
        kept = self.kept['source_id']
        steps = {
            'input': lambda: self.save('Fictional note C.'), 'record': lambda: self.record('decision', [kept]),
            'task': lambda: self.core.capture_task(self.op(), kept, self.kept['revision'], 'Fictional call', self.head(),
                                                   locator=self.op()),
            'entity': lambda: self.core.capture_entity(self.op(), 'Robin Fixture', [kept], self.head(), kind='person'),
            'claim': lambda: self.agent.capture_claim(self.op(), 'library', 'Atlas third', 'loan',
                                                      test_withdrawn_support.VALUE, [self.kept], self.rev()),
            'several': lambda: [self.record('observation', [kept], f'Fictional {n}') for n in range(3)]}
        self.states()
        for name, step in steps.items():
            with self.subTest(name):
                step()
                self.check(advanced=True)
        task = next(iter(self.core.store.read()[1]['personal_tasks']))
        self.core.set_task_status(self.op(), task, 'completed', self.head())
        self.check(advanced=True)
        self.withdraw(self.gone)  # The same with something withheld.
        self.check(advanced=False)
        for name, step in steps.items():
            if name != 'entity':  # Saved already.
                with self.subTest(name, withheld=True):
                    step()
                    self.check(advanced=True)

    def test_an_advance_reads_a_bounded_number_of_rows_and_walks_only_what_changed(self):
        self.withdraw(self.gone)
        self.states()
        self.record('observation', [self.kept['source_id']])
        walked, walk = [], withdrawn_support.dependencies
        counted = types.SimpleNamespace(dependencies=lambda row: walked.append(row) or walk(row), refs=withdrawn_support.refs)
        with patch.object(snapshot_changes, 'withdrawn_support', counted):
            _, counts = request(PostgresStore(self.root).read)
        self.assertEqual((counts['state_loads'], counts['snapshot_cache_advances']), (0, 1))
        self.assertEqual(counts['postgres_queries'], 11)  # Five to learn that something changed, and six for the changes.
        self.assertEqual(len(walked), len(ROLES))  # The one new record, once for each kept Core state.

    def test_anything_else_loads_everything_again(self):
        self.withdraw(self.gone)
        store, gone, kept = self.core.store, self.gone['source_id'], self.kept['source_id']
        workspace = store.workspace
        note = {'domain': 'library', 'kind': 'observation', 'subject': 'Fictional', 'text': SECRET}

        def with_sql(statement, *values):
            def step():
                self.put(('events', self.op(), {**note, 'sources': [kept]}))
                raw_sql(store, statement, *values)
            return step
        steps = {
            'a record citing a withdrawn source': lambda: self.put(('events', 'on-gone', {**note, 'sources': [gone]})),
            'a record citing a withheld record': lambda: self.put(('events', 'on-only', {**note, 'sources': [self.only]})),
            'a withheld record that no longer cites it':
                lambda: self.put(('events', 'on-gone', {**note, 'sources': [kept]})),
            'the same in another scope': lambda: self.put(('events', 'work-note', {**note, 'sources': [kept]}), scope='work'),
            'a removed record': lambda: store.transact(self.op(), {'fixture': 'remove'}, None,
                                                       lambda state, _: {'gone': bool(state['events'].pop('on-gone'))}),
            'a field of the whole scope': lambda: store.transact(self.op(), {'fixture': 'field'}, None,
                                                                 lambda state, _: state.update(fixture_field=1) or {}),
            'a restricted new source': lambda: self.put(
                ('source_registry', 'src-narrow', {'source_id': 'src-narrow', 'path': 'archive/narrow.txt',
                                                   'allowed_roles': ['operator']}), files=['archive/narrow.txt']),
            'a changed source': lambda: self.put(
                ('source_registry', 'src-narrow', {'source_id': 'src-narrow', 'path': 'archive/narrow.txt', 'note': 'Changed',
                                                   'allowed_roles': ['operator']})),
            'a withdrawal among plain changes': lambda: (self.record('observation', [kept]), self.withdraw(self.save('Fictional D.')),
                                                         self.record('observation', [kept])),
            'a purge': lambda: new_process(self.root, 'Core(root, writable=True).store.purge_withdrawn()'),
            'seq moved by hand': with_sql('UPDATE gizmo_pg_workspaces SET seq=seq+1 WHERE workspace=%s', workspace),
            'a source narrowed by hand': with_sql(
                "UPDATE gizmo_pg_sources SET allowed_roles='{operator}' WHERE workspace=%s AND source_id=%s", workspace, kept),
            'a source withdrawn by hand': with_sql(
                'UPDATE gizmo_pg_sources SET withdrawn=true WHERE workspace=%s AND source_id=%s', workspace, kept),
            **{f'a {table} row changed by hand': with_sql(
                f'UPDATE gizmo_pg_{table} SET {field}={field} WHERE workspace=%s AND ctid=(SELECT min(ctid) FROM '
                f'gizmo_pg_{table} WHERE workspace=%s AND {only})', workspace, workspace)
               for table, field, only in (('records', 'payload', "collection='events'"), ('receipts', 'result', "scope='work'"),
                                          ('record_versions', 'payload', "scope='core' AND collection='inputs'"),
                                          ('sources', 'metadata', 'true'))},
            'a record removed by hand': with_sql("DELETE FROM gizmo_pg_records WHERE workspace=%s AND record_id='entity-by-hand'",
                                                 workspace),
            'more rows than are worth it': lambda: self.put(
                *(('entities', f'entity-{n}', {'label': f'Fictional {n}'}) for n in range(snapshot_changes.MAX_ROWS + 1)))}
        self.put(('entities', 'entity-by-hand', {'label': 'Fictional'}))
        self.states()
        for name, step in steps.items():
            with self.subTest(name):
                step()
                self.check(advanced=False)

    def test_a_published_row_then_edited_by_hand_is_read_as_it_is_now(self):
        self.states()
        self.put(('events', 'edited', {'domain': 'library', 'kind': 'observation', 'text': 'Published', 'sources': []}))
        raw_sql(self.core.store, "UPDATE gizmo_pg_records SET payload=payload||'{\"text\":\"By hand\"}' "
                "WHERE workspace=%s AND record_id='edited'", self.core.store.workspace)
        self.check(advanced=None)

    def test_the_switch_loads_everything_after_any_change(self):
        with patch.dict(os.environ, GIZMO_SNAPSHOT_ADVANCE='0'):
            self.states()
            self.record('observation', [self.kept['source_id']])
            self.check(advanced=False)

    def test_an_idle_process_outlasts_a_plain_save_but_not_a_withdrawal_or_a_purge(self):
        store = self.core.store
        for name, change, kept in (
                ('save', lambda: self.record('observation', [self.kept['source_id']]), True),
                ('withdrawal', lambda: self.withdraw(self.gone), False), ('purge', store.purge_withdrawn, False),
                ('by hand', lambda: raw_sql(store, 'UPDATE gizmo_pg_workspaces SET seq=seq+1 WHERE workspace=%s',
                                            store.workspace), False)):
            with self.subTest(name):
                request(store.read)
                still = CACHE._still
                self.assertTrue(still())
                change()
                self.assertEqual(still(), kept)
                with patch.dict(os.environ, GIZMO_SNAPSHOT_ADVANCE='0'):
                    self.assertFalse(still())

    def test_another_history_that_reaches_the_same_numbers(self):
        store = self.core.store
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        postgres_admin.backup(store, folder / 'backup')
        self.record('observation', [self.kept['source_id']], 'Only in the first history')
        self.states()
        ChangeTests.erase(self)
        postgres_admin.restore(folder / 'backup', folder / 'restored', store.dsn, store.workspace, dsn_env='GIZMO_TEST_PG_DSN')
        for n in range(2):
            self.record('observation', [self.kept['source_id']], f'Only in the second history {n}')
        self.check(advanced=False)

    def test_what_is_kept_is_loaded_in_full_again_after_a_while(self):
        self.states()
        with patch.object(snapshot_cache, 'RELOAD_SECONDS', 0):
            self.record('observation', [self.kept['source_id']])
            self.check(advanced=False)
        self.record('observation', [self.kept['source_id']])
        self.check(advanced=True)

    def test_an_advance_that_no_longer_fits_or_was_cleared_keeps_nothing_old(self):
        self.states()
        self.record('observation', [self.kept['source_id']])
        with patch.object(snapshot_cache, 'limit_bytes', lambda: 1):
            _, counts = request(PostgresStore(self.root).read)
        self.assertEqual((counts['snapshot_cache_advances'], counts['state_loads']), (0, 1))
        self.assertFalse([slot for slot in CACHE._kept if slot[0] == 'state'])
        self.states()
        self.record('observation', [self.kept['source_id']])
        between = snapshot_changes.between
        with patch.object(snapshot_changes, 'between', lambda *a: (between(*a), CACHE.clear())[0]):  # A purge meanwhile.
            _, counts = request(PostgresStore(self.root).read)
        self.assertEqual((counts['snapshot_cache_advances'], CACHE._kept), (0, {}))

    def test_generated_histories_read_as_a_cold_load(self):
        """Plain and other changes in any order, one or several between two reads, for every scope and role."""
        advances = 0
        for seed in self.HISTORIES:
            with self.subTest(seed=seed):
                advances += self.history(random.Random(seed), f'h{seed}')
        self.assertGreater(advances, len(self.HISTORIES) * self.STEPS // 5)

    def history(self, rnd, prefix):
        store, workspace = self.core.store, self.core.store.workspace
        sources, records, made, advances = [self.kept['source_id']], [self.partly], 0, 0
        self.states()

        def row(cites):
            return {'domain': 'library', 'kind': 'observation', 'subject': 'Fictional', 'text': f'Fictional {rnd.random()}',
                    'status': 'applied', 'sources': [],
                    **rnd.choice([{'sources': cites}, {'sources': cites[:1], 'approval_sources': cites[1:]},
                                  {'detail': [{'source_ids': cites}]}, {'nested': {'input_id': cites[0]}},
                                  {'claim_id': cites[0]}, {}])}
        for _ in range(self.STEPS):
            must_load = False
            for _ in range(rnd.choice((1, 1, 1, 2, 4))):
                made += 1
                cites = [rnd.choice(sources + records) for _ in range(rnd.randint(1, 2))]
                action = rnd.choices(('record', 'change', 'source', 'save', 'withdraw', 'narrow', 'sql', 'remove', 'purge',
                                      'edit'), (30, 20, 12, 8, 3, 2, 2, 2, 1, 2))[0]
                key = f'{prefix}-{made}'
                if action in ('record', 'change'):
                    if action == 'change' and records:
                        key = rnd.choice(records)
                    scope = rnd.choice(SCOPES)
                    collection = rnd.choice({'core': ('events', 'entities', 'uploads'), 'work': ('events', 'proposals'),
                                             'evolution': ('repairs', 'claim_changes')}[scope])
                    self.put((collection, key, {**row(cites), 'source_id': key}), scope=scope)
                    records.append(key)
                elif action == 'source':
                    path = f'archive/{prefix}/{rnd.randint(1, 6)}.txt'
                    try:
                        self.put(('source_registry', key, {'source_id': key, 'path': path, **({'sources': cites} if made % 2 else {})}),
                                 files=[path])
                        sources.append(key)
                    except PermissionError:  # It cites, or its path held, something withdrawn.
                        pass
                elif action == 'save':
                    sources.append(self.save(f'Fictional {key}.')['source_id'])
                else:
                    # The others may change nothing, or only a row published since the last read, which is then read as it is.
                    must_load |= action == 'withdraw'
                    source = rnd.choice(sources)
                    if action == 'withdraw':
                        self.withdraw(self.save(f'Fictional {key} to withdraw.'))
                    elif action == 'narrow':
                        raw_sql(store, 'UPDATE gizmo_pg_sources SET allowed_roles=%s WHERE workspace=%s AND source_id=%s',
                                rnd.choice((['operator'], ['operator', 'reader'], list(ROLES))), workspace, source)
                    elif action == 'sql':
                        raw_sql(store, 'UPDATE gizmo_pg_sources SET withdrawn=NOT withdrawn WHERE workspace=%s AND source_id=%s',
                                workspace, source)
                    elif action == 'remove':
                        removed = f'removed-{key}'
                        self.put(('events', removed, row(cites)))
                        self.states()
                        # A record that cites something withdrawn is not in the state a save loads, so nothing is removed.
                        must_load = removed in store.read()[1]['events']
                        store.transact(self.op(), {'fixture': key}, None, lambda state, _: state['events'].pop(removed, None) or {})
                    elif action == 'edit':
                        raw_sql(store, "UPDATE gizmo_pg_records SET payload=payload||jsonb_build_object('edited',%s::text) "
                                'WHERE workspace=%s AND record_id=%s', key, workspace, rnd.choice(records))
                    else:
                        store.purge_withdrawn()
            advances += self.check(advanced=False if must_load else None)
        return advances

    def test_a_publication_between_two_reads_while_others_write(self):
        """Writers in three scopes, and withdrawals, while requests of every role advance: each request equals a full
        load of its own transaction."""
        stop, errors, counted = threading.Event(), [], request_metrics.Counter()

        def guard(run):
            def call():
                try:
                    run()
                except BaseException as error:
                    errors.append(error)
                    stop.set()
            return threading.Thread(target=call)

        def write(scope):
            def run():
                for n in range(12):
                    publish(self.root, scope, 'events' if scope != 'evolution' else 'repairs', f'{scope}-race-{n}',
                            {'domain': 'library', 'kind': 'observation', 'subject': 'Fictional', 'status': 'applied',
                             'repair_id': f'{scope}-race-{n}', 'text': f'Fictional {n}', 'sources': [self.kept['source_id']]})
                    time.sleep(.02)
            return guard(run)

        def read(role, scope):
            store = PostgresStore(self.root, scope, role=role)

            def once():
                kept = canonical(loaded(store))
                revision, _, state, receipts = store._load_uncached()
                self.assertEqual(kept[:5], canonical([revision, state, state.seq, state.withheld_records, receipts]))

            def run():
                while not stop.is_set():
                    counted.update(request(once)[1])
            return guard(run)
        readers = [read(role, scope) for role in ('operator', 'reader') for scope in SCOPES]
        writers = [write(scope) for scope in SCOPES]
        for thread in (*readers, *writers):
            thread.start()
        try:
            for thread in writers:
                thread.join()
            self.withdraw(self.gone)
            time.sleep(.2)
        finally:
            stop.set()
            for thread in readers:
                thread.join()
        if errors:
            raise errors[0]
        self.assertGreater(counted['snapshot_cache_advances'], 0)
        self.compare()


if __name__ == '__main__':
    unittest.main()
