"""Per-record write concurrency on the PostgreSQL store, on fictional data.

A write conflicts only when a record or file it changes was published after the
revision its caller named. Set GIZMO_TEST_PG_DSN to an isolated test database.
"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from uuid import uuid4

from store import Conflict

WRITERS = 12


@unittest.skipUnless(os.environ.get('GIZMO_TEST_PG_DSN'), 'Dedicated PostgreSQL test database required')
class PerRecordConcurrencyTests(unittest.TestCase):
    def setUp(self):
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

    def test_claim_captures_in_other_domains_from_one_evolution_revision_are_saved(self):
        from evolution import Evolution
        evolution = Evolution(self.root, writable=True)
        source = {'source_id': self.source[0], 'revision': self.source[1], 'locator': 'line 1'}
        stale = evolution.discover_evolution(include_details=False)['revision']
        first = evolution.capture_claim('op-claim-1', 'shelves', 'shelf-1', 'state', 'tidy', [source], stale)
        # A different domain: in the same domain a capture that nominates a contract draft supersedes
        # the first capture's draft, a record changed after stale, so it still conflicts.
        second = evolution.capture_claim('op-claim-2', 'cupboards', 'cupboard-2', 'state', 'dusty', [source], stale)
        self.assertNotEqual(first['result']['claim_id'], second['result']['claim_id'])
        # Same domain: this capture's contract-gap nomination supersedes the draft the first capture
        # nominated after stale, so it conflicts until Evolution treats captures as additive.
        with self.assertRaisesRegex(Conflict, 'record this write changes'):
            evolution.capture_claim('op-claim-3', 'shelves', 'shelf-3', 'state', 'dusty', [source], stale)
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


if __name__ == '__main__':
    unittest.main()
