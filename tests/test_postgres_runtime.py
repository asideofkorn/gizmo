"""Same independently synthetic capability contracts over PostgreSQL, with Git forbidden.

Run with GIZMO_TEST_PG_DSN against the dedicated migrated test database. No archived
or personal corpus is present here. Setup intercepts only the three legacy fixture
Git initialization calls, replacing them with an empty PostgreSQL workspace.
"""
import json
import copy
import hashlib
import asyncio
import concurrent.futures
import sys
from tempfile import TemporaryDirectory
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_evolution import EvolutionTests, owner_word
from test_evolution_identity import IdentityEvolutionTests
from core import Core
from evolution import Evolution
from postgres_store import PostgresStore
import evolution_identity
import read_session
from test_evolution_batch import SealedBatchTests
from test_evolution_repair import RepairTests
import test_claim_evidence_work
import test_claim_history
import test_claim_updates
import test_standing_approval
import test_source_trust
import test_withdrawn_support
from test_claim_updates import VALUE
from store import Conflict


class PostgreSQLFixture:
    def setUp(self):
        if not os.environ.get("GIZMO_TEST_PG_DSN"):
            self.skipTest("Set GIZMO_TEST_PG_DSN to an isolated migrated PostgreSQL database")
        original = subprocess.run
        def without_git(args, *pos, **kw):
            if args and args[0] == "git":
                root = Path(args[2])
                rest = args[3:]
                if rest[0] == "init" and not (root / "postgres.json").exists():
                    from postgres_store import PostgresStore
                    PostgresStore.initialize(root, os.environ["GIZMO_TEST_PG_DSN"],
                        "synthetic-" + uuid4().hex, dsn_env="GIZMO_TEST_PG_DSN")
                elif rest[0] != "add" and "commit" not in rest:
                    raise AssertionError("PostgreSQL capability invoked Git: " + repr(rest))
                return subprocess.CompletedProcess(args, 0, b"", b"")
            return original(args, *pos, **kw)
        self.git_guard = patch("subprocess.run", side_effect=without_git)
        self.git_guard.start()
        self.addCleanup(self.git_guard.stop)
        super().setUp()
        # From here even initialization commands are prohibited.
        def runtime_without_git(args, *pos, **kw):
            if args and args[0] == "git":
                raise AssertionError("Git is unavailable to PostgreSQL operational persistence")
            return original(args, *pos, **kw)
        self.git_guard.stop()
        self.git_guard = patch("subprocess.run", side_effect=runtime_without_git)
        self.git_guard.start()
        self.addCleanup(self.git_guard.stop)


class PostgresDatedClaimTests(PostgreSQLFixture, test_claim_updates.DatedClaimTests):
    def test_erasing_the_later_claims_source_reopens_the_earlier_claim(self):
        requested = self.dated('requested', '2026-01-05')
        source = self.note('Private fixture note: ready.')
        ready = self.dated('private-ready', '2026-02-01', source=source)
        self.assert_current([ready], [requested])
        self.withdraw(source)
        self.core.store.purge_withdrawn()
        self.assertNotIn(ready, self.e.store.read()[1].get('claims', {}))
        view = self.assert_current([requested])
        self.assertFalse({'closed_on', 'closed_by'} & set(view['matches'][0]))
        with self.e.store._connect() as conn:
            rows = conn.execute('SELECT version FROM gizmo_pg_claim_versions WHERE workspace=%s AND claim_id=%s',
                                (self.e.store.workspace, requested)).fetchall()
        self.assertEqual(len(rows), 1)  # the close was never stored on the earlier claim


class PostgresClaimUpdateTests(PostgreSQLFixture, test_claim_updates.ClaimUpdateTests):
    def test_erasing_an_updates_source_erases_the_claim(self):
        claim = self.loan(); source = self.note('Private fixture note.')
        self.agent.update_claim('erased-update', claim, [source], 'Private fixture reason', self.rev(),
                                changes={'stage':'private-stage'})
        self.withdraw(source)
        self.core.store.purge_withdrawn()
        self.assertNotIn(claim, self.e.store.read()[1].get('claims', {}))
        with self.e.store._connect() as conn:
            for table in ('gizmo_pg_records', 'gizmo_pg_record_versions', 'gizmo_pg_claim_versions'):
                kept = conn.execute(f'SELECT payload::text FROM {table} WHERE workspace=%s', (self.e.store.workspace,)).fetchall()
                self.assertNotIn('private-stage', str(kept), table)

    def test_claim_version_rows_keep_protection_in_step_with_approval(self):
        claim = self.loan(); self.update(claim, {'stage':'ready'})
        approval = self.owner(); self.correct(claim, {**test_claim_updates.VALUE, 'stage':'ready', 'shelf':'Mine'}, **approval)
        self.legacy(claim)
        with self.e.store._connect() as conn:
            rows = conn.execute('SELECT version, protected, payload->>\'approval\' FROM gizmo_pg_claim_versions '
                                'WHERE workspace=%s AND claim_id=%s ORDER BY version', (self.e.store.workspace, claim)).fetchall()
        self.assertEqual([tuple(row) for row in rows], [(1, False, 'none'), (2, False, 'none'), (3, True, 'explicit'),
                                                         (4, True, None)])

    def test_erasing_the_users_words_erases_the_claim(self):
        claim = self.loan(); approval = self.owner('Fictional owner: the private shelf, yes.')
        self.correct(claim, {**test_claim_updates.VALUE, 'shelf':'private-shelf'}, **approval)
        self.withdraw(approval['approval_sources'][0])
        self.core.store.purge_withdrawn()
        self.assertNotIn(claim, self.e.store.read()[1].get('claims', {}))

    def test_undoing_a_repair_over_an_erased_version_is_refused(self):
        claim = self.loan(); source, other = self.note('Ready.'), self.note('Replacement.')
        self.update(claim, {'stage':'ready'}, source)
        repair = self.repair(claim, other, {**test_claim_updates.VALUE, 'title':'Replaced'})
        self.withdraw(source); self.core.store.purge_withdrawn()
        with self.assertRaisesRegex(ValueError, 'erased'):
            self.e.rollback_claim_repair(self.op(), repair, 'Undo', self.rev())


class PostgresClaimHistoryTests(PostgreSQLFixture, test_claim_history.ClaimHistoryTests):
    def test_history_lists_an_erased_version_without_its_content(self):
        claim = self.loan(); source = self.note('Private fixture note.')
        self.update(claim, {'stage': 'private-stage'}, source); self.update(claim, {'stage': 'lent'})
        self.withdraw(source); self.core.store.purge_withdrawn()
        seen = self.history(claim)
        self.assertEqual([v['status'] for v in seen['versions']], ['available', 'withdrawn', 'available'])
        self.assertNotIn('private-stage', str(seen))
        self.assertEqual({e['approval'] for e in seen['fields'].values()}, {'none'})

    def test_a_correction_over_an_erased_version_cannot_be_relabelled(self):
        claim = self.loan(); source = self.note('Private fixture note.'); self.update(claim, {'stage': 'private-stage'}, source)
        test_claim_updates.legacy_correction(self.e, self.op(), claim, {**test_claim_updates.VALUE, 'shelf': 'Mine'}, 'Shelf')
        self.withdraw(source); self.core.store.purge_withdrawn()
        self.rejected(ValueError, 'erased', lambda: self.relabel(claim))
        self.assertEqual(self.history(claim)['versions'][-1]['status'], 'source_unavailable')


class PostgresRelabelTests(PostgreSQLFixture, test_claim_history.RelabelTests):
    pass


class PostgresRetireTests(PostgreSQLFixture, test_claim_history.RetireTests):
    def split(self, **call):
        claim = self.shelve(); source = self.note('Private fixture note.')
        self.update(claim, {'stage': 'private-stage'}, source)
        change = self.retire({'claim_id': claim, 'split_into': test_claim_history.PARTS}, **call)
        return claim, source, change, change['claims'][0]['replaced_by']

    def stored(self):
        with self.e.store._connect() as conn:
            return {table: str(conn.execute(f'SELECT payload::text FROM {table} WHERE workspace=%s', (self.e.store.workspace,)).fetchall())
                    for table in ('gizmo_pg_records', 'gizmo_pg_record_versions', 'gizmo_pg_claim_versions')}

    def test_erasing_a_source_erases_it_from_the_split_claim_and_its_part_only(self):
        claim, source, _, (place, stage) = self.split()
        self.withdraw(source); self.core.store.purge_withdrawn()
        for table, kept in self.stored().items():
            self.assertNotIn('private-stage', kept, table)
        state = self.e.store.read()[1]
        self.assertEqual((list(state['claims']), list(state['retired_claims'])), ([place], []))
        self.assertEqual(self.matched(), {place})

    def test_erasing_an_earlier_source_of_a_retired_claim_keeps_its_other_versions(self):
        claim = self.loan(); source = self.note('Private fixture note.')
        self.update(claim, {'stage': 'private-stage'}, source); self.update(claim, {'stage': 'lent'})
        self.retire({'claim_id': claim}); self.withdraw(source); self.core.store.purge_withdrawn()
        self.assertEqual([v['status'] for v in self.history(claim)['versions']], ['available', 'withdrawn', 'available'])
        for table, kept in self.stored().items():
            self.assertNotIn('private-stage', kept, table)

    def test_erasing_the_yes_behind_a_split_keeps_it_and_undo_then_needs_the_user(self):
        words = self.owner('Fictional owner: the private yes.')
        claim, _, change, parts = self.split(approval=words)
        self.withdraw(words['approval_sources'][0]); self.core.store.purge_withdrawn()
        self.assertEqual((self.matched(), self.history(claim)['changes']), (set(parts), []))
        self.rejected(PermissionError, 'their word', lambda: self.undo(change))
        self.undo(change, approval=self.owner())
        self.assertEqual(self.matched(), {claim})


class PostgresStandingRuleTests(PostgreSQLFixture, test_standing_approval.StandingRuleTests):
    def test_erasing_the_words_behind_a_rule_erases_it_and_its_claims_only(self):
        approval = self.owner('Fictional owner: the private routine, yes.')
        claim = self.loan(); kept = self.loan(boot=False, value={**test_claim_updates.VALUE, 'title': 'Kept'})
        rule = self.rule(approval=approval, trigger='Private fixture trigger'); other = self.rule()
        self.move(claim, rule); self.withdraw(approval['approval_sources'][0])
        self.core.store.purge_withdrawn()
        state = self.e.store.read()[1]
        self.assertEqual((list(state['standing_rules']), list(state['claims'])), ([other], [kept]))
        with self.e.store._connect() as conn:
            for table in ('gizmo_pg_records', 'gizmo_pg_record_versions'):
                rows = conn.execute(f'SELECT payload::text FROM {table} WHERE workspace=%s', (self.e.store.workspace,)).fetchall()
                self.assertNotIn('Private fixture trigger', str(rows), table)


class PostgresProposedChangeTests(PostgreSQLFixture, test_standing_approval.ProposedChangeTests):
    def test_erasing_a_proposals_source_erases_the_proposal_only(self):
        claim = self.loan(); source = self.notice('Private fixture note.')
        self.propose(claim, {'stage': 'private-stage'}, source)
        waiting = self.propose(claim, {'shelf': 'B2'})['proposal_id']
        self.withdraw(source); self.core.store.purge_withdrawn()
        self.assertEqual([p['proposal_id'] for p in self.proposed()], [waiting])
        with self.e.store._connect() as conn:
            for table in ('gizmo_pg_records', 'gizmo_pg_record_versions'):
                rows = conn.execute(f'SELECT payload::text FROM {table} WHERE workspace=%s', (self.e.store.workspace,)).fetchall()
                self.assertNotIn('private-stage', str(rows), table)


class PostgresRecordApprovalTests(PostgreSQLFixture, test_standing_approval.RecordApprovalTests):
    pass


# Every store-backed class in the trust tests runs here too, so a test added there cannot stay Git-only.
for _name, _base in sorted(vars(test_source_trust).items()):
    if isinstance(_base, type) and issubclass(_base, test_source_trust.Fixture) and issubclass(_base, unittest.TestCase):
        globals()['PostgresTrust' + _name] = type('PostgresTrust' + _name, (PostgreSQLFixture, _base), {'__module__': __name__})


# Every store-backed class in the withdrawal tests runs here too.
for _name, _base in sorted(vars(test_withdrawn_support).items()):
    if isinstance(_base, type) and issubclass(_base, test_withdrawn_support.Fixture) and issubclass(_base, unittest.TestCase):
        globals()['PostgresWithdrawn' + _name] = type('PostgresWithdrawn' + _name, (PostgreSQLFixture, _base),
                                                      {'__module__': __name__})


class PostgresWithdrawalRoleTests(PostgreSQLFixture, test_withdrawn_support.Fixture, unittest.TestCase):
    """Every read this change added or widened applies the role's limits before it reveals anything, IDs and
    counts included: a source a role could never read stays unreadable to it after withdrawal."""

    def restrict(self, source):
        def apply(state, _):
            state['inputs'][source['source_id']]['allowed_roles'] = ['operator']
            return {}
        self.core.store.transact(self.op(), {'fixture': 'restrict'}, self.head(), apply)

    def test_what_a_withdrawal_reached_through_a_private_source_stays_out_of_a_readers_view(self):
        from core import Core
        from evolution import Evolution
        claim = self.loan()
        private, public = self.save('Fictional private note.'), self.save('Fictional public note.')
        only = self.record('observation', [private['source_id']])
        mixed = self.record('observation', [private['source_id'], public['source_id']])
        on_private = self.agent.capture_claim(self.op(), 'library', 'Atlas private', 'loan', VALUE, [private],
                                              self.rev())['result']['claim_id']
        proposal = self.propose(claim, {'stage': 'ready'}, private)['proposal_id']
        self.restrict(private)
        self.withdraw(private)
        reader, evolution_reader = Core(self.root), Evolution(self.root)
        everything = json.dumps([reader.get_context(only), reader.get_context(mixed), reader.get_context(private['source_id']),
                                 reader.get_context('Atlas'), reader.discover(task='find a loan', domain='library')])
        for hidden in (only, mixed):
            self.assertNotIn(hidden, everything)
        view = evolution_reader.query_domain('library')
        self.assertEqual(view['proposed_affected'], [])
        self.assertNotIn(proposal, json.dumps(view))
        self.assertTrue(all('support' not in gap and 'affected_by_withdrawal' not in gap for gap in view['gaps']))
        # The operator, who could read the source, still sees what it reached.
        self.assertTrue(self.found(only)[0]['affected_by_withdrawal'])
        self.assertEqual(self.view()['proposed_affected'][0]['proposal_id'], proposal)
        self.assertIn(on_private, {gap['claim_id'] for gap in self.view()['gaps'] if gap.get('affected_by_withdrawal')})

    def test_a_record_reaching_a_private_source_through_another_record_stays_out(self):
        from core import Core
        private = self.save('Fictional private note.')
        first = self.record('observation', [private['source_id']])
        second = self.record('observation', [first])
        self.restrict(private)
        self.withdraw(private)
        self.assertNotIn(second, json.dumps(Core(self.root).get_context(second)))


class PostgresClaimEvidenceWorkTests(PostgreSQLFixture, test_claim_evidence_work.EvidenceWork):
    restrict = PostgresWithdrawalRoleTests.restrict

    def work(self):
        """What one query_domain request costs: SQL queries, and Core states loaded from history."""
        import request_metrics
        attempt, loads = request_metrics.Attempt('query_domain'), []
        original = PostgresStore.historical_state
        def counting(store, revision):
            loads.append(revision)
            return original(store, revision)
        token = request_metrics.CURRENT.set(attempt)
        try:
            # The request loads for itself: what a process keeps between reads (PRs 109 and 118) would change the count.
            with patch.dict(os.environ, GIZMO_SNAPSHOT_CACHE_MB='0'), \
                    patch.object(PostgresStore, 'historical_state', counting):
                view = self.request()
        finally:
            request_metrics.CURRENT.reset(token)
        self.assertEqual(view['gaps'], [])
        return attempt.counts['postgres_queries'], loads

    def test_queries_and_historical_loads_do_not_grow_with_the_claims(self):
        self.loan()
        shared, events = self.save('Fictional shared note.'), [self.event() for _ in range(2)]
        costs = []
        for names in (range(2), range(2, 10)):
            for n in names:
                self.cite(n, [shared, *events, self.save(f'Fictional note {n}.')])
            queries, loads = self.work()
            costs.append(queries)
            self.assertEqual(loads, [])
        self.assertEqual(costs[0], costs[1])

    def test_a_claim_save_reads_the_cited_files_together(self):
        import request_metrics
        self.loan()
        costs = []
        for names in (range(2), range(2, 10)):
            for n in names:
                self.cite(n, [self.save(f'Fictional note {n}.')])
            source, attempt = self.save('Fictional last note.'), request_metrics.Attempt('capture_claim')
            token = request_metrics.CURRENT.set(attempt)
            try:
                self.cite(f'last {len(costs)}', [source])
            finally:
                request_metrics.CURRENT.reset(token)
            costs.append(attempt.counts['blob_cache_misses'])
        self.assertEqual(costs[0], costs[1])

    def test_what_a_role_may_not_read_stays_unavailable(self):
        self.loan()
        kept, private = self.save('Fictional public note.'), self.save('Fictional private note.')
        link = self.record('observation', [private['source_id']])
        event = self.event([link])  # reaches the private note only through link's version at this revision
        for name, sources in (('kept', [kept]), ('private', [kept, private]), ('event', [event])):
            self.cite(name, sources)
        self.restrict(private)
        def relink(state, _):
            state['events'][link]['sources'] = [kept['source_id']]
            return {}
        self.core.store.transact(self.op(), {'fixture': 'relink'}, self.head(), relink)
        reader = Evolution(self.root)
        view = self.same_as_separate_checks(reader)
        self.assertIn(event['source_id'], reader.core_store.read()[1]['events'])
        for source, expected in ((kept, 'available'), (private, 'unavailable'), (event, 'unavailable')):
            self.assertEqual(self.availability(view, source), {expected})
        self.assertEqual(self.availability(self.same_as_separate_checks(), private), {'available'})

    def test_a_cited_record_reads_as_its_whole_historical_state_shows_it(self):
        """Random records citing one another, edited over several revisions, with sources restricted and withdrawn."""
        import random
        from postgres_store import ROLES
        chosen, hidden, shown = random.Random(7), 0, 0
        for graph in range(3):
            root = self.root / f'graph-{graph}'
            store = PostgresStore.initialize(root, os.environ['GIZMO_TEST_PG_DSN'], 'synthetic-' + uuid4().hex,
                                             dsn_env='GIZMO_TEST_PG_DSN')
            inputs, events = [f'in-{n}' for n in range(8)], [f'ev-{n}' for n in range(14)]
            others = {'personal_tasks': ['tk-0', 'tk-1'], 'entities': ['ent-0', 'ent-1']}
            everything = [*inputs, *events, *sum(others.values(), [])]
            def edit(state, _):
                for key in chosen.sample(inputs, 3):
                    if key not in state.get('withdrawn_inputs', {}):
                        state.setdefault('inputs', {})[key] = {'source_id': key, 'path': f'inputs/{key}.md', 'n': chosen.random()}
                for collection, keys in (('events', events), *others.items()):
                    for key in chosen.sample(keys, len(keys) // 2):
                        edge = chosen.choice(('sources', 'approval_sources', 'claim_ids', 'pair'))
                        state.setdefault(collection, {})[key] = {'text': str(chosen.random()), 'nested': {
                            edge: chosen.sample(everything, chosen.choice((0, 1, 1, 2)))}}
                if events and chosen.random() < .3:
                    state['events'].pop(chosen.choice(events), None)
                return {}
            revisions = [store.transact(f'edit-{n}', {'n': n}, None, edit)['revision'] for n in range(6)]
            def close(state, _):
                for key, roles in zip(chosen.sample(sorted(state['inputs']), 2), (['operator'], ['operator', 'reviewer'])):
                    state['inputs'][key]['allowed_roles'] = roles
                key = chosen.choice(sorted(state['inputs']))
                state.setdefault('withdrawn_inputs', {})[key] = {'source_id': key, 'path': state['inputs'].pop(key)['path']}
                return {}
            for closed in (False, True):
                if closed:
                    revisions.append(store.transact('close', {}, None, close)['revision'])
                for role in sorted(ROLES):
                    view = store.sibling('core', role=role)
                    wanted = {(key, revision) for key in events for revision in [*revisions, 'pg:' + '0' * 32]}
                    whole = {revision: view.historical_state(revision).get('events', {}) for revision in revisions}
                    expected = {(key, revision): whole[revision][key] for revision in revisions for key in whole[revision]}
                    with read_session.scope():
                        self.assertEqual(view.read()[1].records_at('events', wanted), expected, (graph, role, closed))
                    shown += len(expected)
                    if closed:
                        hidden += sum(key not in whole[revision] for key, revision in wanted if revision in whole)
        self.assertGreater(hidden, 100)
        self.assertGreater(shown, 100)

    def test_a_batch_keeps_every_single_file_outcome(self):
        self.loan()
        kept, damaged, private = (self.save(f'Fictional note {n}.') for n in range(3))
        evolution_revision, store = self.rev(), self.core.store
        inputs = store.read()[1]['inputs']
        path = lambda source: inputs[source['source_id']]['path']
        with store._connect() as conn:
            conn.execute("UPDATE gizmo_pg_files SET content='edited' WHERE workspace=%s AND path=%s",
                         (store.workspace, path(damaged)))
        self.restrict(private)
        reader = Core(self.root).store
        wanted = [(path(kept), kept['revision']), (path(damaged), damaged['revision']), (path(private), private['revision']),
                  ('inputs/none.md', kept['revision']), (path(kept), 'pg:' + '0' * 32), (path(kept), evolution_revision)]
        def outcome(state, pair):
            try:
                return state.source_bytes(*pair)
            except (ValueError, OSError) as error:
                return type(error), str(error)
        with read_session.scope():
            alone = [outcome(reader.read()[1], pair) for pair in wanted]
        with read_session.scope():
            state = reader.read()[1]
            state.prefetch_sources(wanted)
            self.assertEqual({found[0] for found in state._source_files}, {path(kept)})
            self.assertEqual([outcome(state, pair) for pair in wanted], alone)
        self.assertIsInstance(alone[0], bytes)
        self.assertEqual([found[0] for found in alone[1:]],
                         [ValueError, PermissionError, FileNotFoundError, ValueError, ValueError])


class RestrictedAfterWithdrawalTests(unittest.TestCase):
    """The first review probe of this change, against the store's own functions with a fake connection."""

    def test_a_withdrawn_source_the_role_could_never_read_stays_restricted(self):
        class Connection:
            def execute(self, *_):
                class Rows:
                    def fetchall(self):
                        return [('in-private', True, ['operator'], {}), ('in-public', True, ['operator', 'reader'], {})]
                return Rows()
        store = PostgresStore.__new__(PostgresStore)
        store.workspace, store.role = 'synthetic', 'reader'
        restricted = store._restricted_uncached(Connection())
        self.assertEqual(restricted, frozenset({'in-private'}))
        raw = {'events': {'ev-1': {'source_id': 'ev-1', 'domain': 'library', 'kind': 'observation', 'sources': ['in-private']},
                          'ev-2': {'source_id': 'ev-2', 'domain': 'library', 'kind': 'observation', 'sources': ['in-public']},
                          'ev-3': {'source_id': 'ev-3', 'domain': 'library', 'kind': 'observation', 'sources': [],
                                   'claim_id': 'in-private'}}}
        self.assertEqual(sorted(PostgresStore._withheld(raw, {'events': {}}, restricted)), ['ev-2'])


class PostgresEvolutionTests(PostgreSQLFixture, EvolutionTests):
    def test_withdrawal_hides_saved_worker_checkpoint(self):
        self.boot();self.claim('employment',{'organization':'Sample Studio'})
        work=self.w.list_evolution_work()['eligible'][0]['work_id']
        attempt=self.w.claim_evolution_work(self.op(),work)['result']['attempt']
        self.w.checkpoint_evolution_work(self.op(),work,attempt,'Private fixture checkpoint quotes Example Labs.')
        self.core.withdraw_input(self.op(),self.source['source_id'],'Fixture withdrawal',self.core.discover()['revision'])
        result=self.w.get_evolution_work(work,attempt)
        self.assertNotIn('Private fixture checkpoint',json.dumps(result))
        self.assertIn('withheld',result['checkpoint'])

    def test_withdrawal_hides_saved_worker_blocker(self):
        self.boot();self.claim('employment',{'organization':'Sample Studio'})
        work=self.w.list_evolution_work()['eligible'][0]['work_id']
        attempt=self.w.claim_evolution_work(self.op(),work)['result']['attempt']
        self.w.block_evolution_work(self.op(),work,attempt,'Private fixture blocker quotes Example Labs.')
        self.core.withdraw_input(self.op(),self.source['source_id'],'Fixture withdrawal',self.core.discover()['revision'])
        result=self.w.list_evolution_work()
        self.assertNotIn('Private fixture blocker',json.dumps(result))
        self.assertIn('withheld',result['blocked'][0]['reason'])

    def test_atomic_source_guard_rejects_withdrawal_between_validation_and_publish(self):
        self.boot(); self.claim('employment', {'organization':'Sample Studio'}); candidate=self.candidate()
        original = self.e.store.transact
        fired = []
        def transact(op, payload, expected, apply):
            def race(state, revision):
                result = apply(state, revision)
                if not fired:
                    fired.append(True)
                    self.core.withdraw_input('concurrent-withdraw', self.source['source_id'],
                        'Withdraw during review', self.core.store.read()[0])
                return result
            return original(op, payload, expected, race)
        with patch.object(self.e.store, 'transact', side_effect=transact), self.assertRaises(Conflict):
            self.e.review_domain_change(self.op(), candidate, True, 'Reviewed', self.rev())
        self.assertTrue(fired)
        self.assertEqual(self.e.discover_evolution()['contracts']['people']['version'], 1)

    def cite_new_inputs(self, count, start=0):
        """Claims that each cite their own input, so every one pins a different Core revision."""
        for i in range(start, start + count):
            saved = self.core.capture_input(operation_id=f'fiction-{i}', title=f'Fictional ledger {i}', input_type='observation',
                content=f'Fictional ledger {i} is kept.', author='Fixture source', captured='2026-12-03', coverage='full',
                tags=['fixture'], expected_revision=self.core.discover()['revision'])
            source = {'source_id':saved['result']['source_id'], 'revision':saved['revision'], 'locator':'line 1'}
            result = self.e.capture_claim(f'ledger-{i}', 'fiction', f'ledger-{i}', 'kept', True, [source], self.rev())
        return result['result']['claim_id'], source

    def test_claim_save_loads_source_authorization_once_however_many_inputs_are_cited(self):
        import read_session
        claim, source = self.cite_new_inputs(6)
        approval = owner_word(self.core)
        for label, save in (
                ('capture', lambda: self.e.capture_claim('last', 'fiction', 'ledger-x', 'kept', True, [source], self.rev())),
                ('correct', lambda: self.e.correct_claim('fix', claim, False, 'Fictional correction', self.rev(), **approval))):
            with self.subTest(label):
                calls = {'_denied_uncached':0, '_path_bindings_uncached':0, '_open_snapshot':0}
                def counted(name):
                    original = getattr(PostgresStore, name)
                    def run(store, *args):
                        # Core loads outside the checks apply the withdrawal list too; count only the checks' own.
                        calls[name] += name != '_denied_uncached' or read_session.CURRENT.get() is not None
                        return original(store, *args)
                    return patch.object(PostgresStore, name, run)
                revision = self.rev()
                with patch.object(self, 'rev', lambda: revision), counted('_denied_uncached'), \
                        counted('_path_bindings_uncached'), counted('_open_snapshot'):
                    save()
                self.assertEqual(calls, {'_denied_uncached':1, '_path_bindings_uncached':1, '_open_snapshot':1})

    def test_withdrawal_during_evidence_checks_refuses_the_claim_save(self):
        import read_session
        claim, _ = self.cite_new_inputs(3)
        approval = owner_word(self.core)
        revision = self.rev()
        original = Evolution._input_check
        fired = []
        def race(evolution, state, record, pinned):
            result = original(evolution, state, record, pinned)
            if not fired:
                fired.append(True)
                self.assertIsNone(read_session.CURRENT.get())
                self.core.withdraw_input('withdraw-midway', record['source_id'],
                    'Fixture withdrawal', self.core.store.read()[0])
            return result
        with patch.object(Evolution, '_input_check', race), self.assertRaisesRegex(Conflict, 'Source changed'):
            self.e.correct_claim('fix-midway', claim, False, 'Fictional correction', revision, **approval)
        self.assertTrue(fired)
        self.assertEqual(self.rev(), revision)
        self.assertIsNone(self.e._core_pin)

    def test_evidence_snapshot_is_closed_before_publication(self):
        claim, _ = self.cite_new_inputs(2)
        approval = owner_word(self.core)
        opened, at_commit = [], []
        original_open, original_fence = PostgresStore._open_snapshot, PostgresStore._lease_fence
        def opening(store):
            connection, conn = original_open(store)
            opened.append(connection)
            return connection, conn
        def fence(store, *args):
            at_commit.extend(connection.closed for connection in opened)
            return original_fence(store, *args)
        revision = self.rev()
        with patch.object(PostgresStore, '_open_snapshot', opening), patch.object(PostgresStore, '_lease_fence', fence):
            self.e.correct_claim('fix-closed', claim, False, 'Fictional correction', revision, **approval)
        self.assertEqual(at_commit, [True])


class PostgresBatchTests(PostgreSQLFixture, SealedBatchTests):
    pass


class PostgresRepairTests(PostgreSQLFixture, RepairTests):
    def test_fresh_stdio_reviewer_retrieves_skill_and_applies_scoped_repair(self):
        import test_evolution_repair as fixture
        original = fixture.StdioServerParameters
        def configured(**kwargs):
            return original(**kwargs, env={**os.environ, "PATH":"/nonexistent"})
        with patch.object(fixture, "StdioServerParameters", side_effect=configured):
            super().test_fresh_stdio_reviewer_retrieves_skill_and_applies_scoped_repair()

    def test_source_withdrawal_at_publication_prevents_partial_application(self):
        proposal,_ = self.propose(self.request())
        work_id = proposal['next_work_id']; attempt = self.lease(self.reviewer, work_id)
        original = self.reviewer.store.transact
        fired = []
        def transact(op, payload, expected, apply):
            def race(state, revision):
                result = apply(state, revision)
                if not fired:
                    fired.append(True)
                    self.core.withdraw_input('withdraw', self.source['source_id'],
                        'Fixture withdrawal', self.core.store.read()[0])
                return result
            return original(op, payload, expected, race)
        with patch.object(self.reviewer.store, 'transact', side_effect=transact), self.assertRaises(Conflict):
            self.reviewer.submit_evolution_result(self.op(), work_id, attempt,
                {'decision':'approve', 'reason':'Source changed at publication', 'evidence':[self.bounds]})
        self.assertTrue(fired)
        self.assertEqual(self.latest()['version'], 1)
        self.assertEqual(self.owner.list_claim_repairs()['repairs'][0]['status'], 'awaiting_review')


class PostgresIdentityTests(PostgreSQLFixture, IdentityEvolutionTests):
    """Established identity behavior, with a genuinely scoped proposer connection."""
    def setUp(self):
        super().setUp()
        proposer_root = self.root / 'proposer'
        PostgresStore.initialize(proposer_root, os.environ['GIZMO_TEST_PG_DSN'],
            self.core.store.workspace, role='proposer', dsn_env='GIZMO_TEST_PG_DSN')
        # The base crash-recovery case creates its second worker at self.root;
        # keep that connection equally restricted, while owner/Core retain their
        # original operator objects. No clients are attached to these fixtures.
        self.root = proposer_root
        self.worker = Evolution(self.root, writable=True, worker_id='worker-a', clock=lambda: self.tick[0])

    def test_scoped_proposer_cannot_create_operator_or_publish_generic_core_effect(self):
        work_id = self.enqueue()
        self.accept(work_id)
        with self.assertRaises(PermissionError):
            Core(self.root, writable=True)
        with self.assertRaises(PermissionError):
            self.worker.core_store.transact('forbidden-core', {'tool': 'capture_observation'},
                self.worker.core_store.read()[0], lambda state, rev: state.update(untrusted=True))
        self.worker.apply_identity_results('apply', work_id)
        self.assertEqual('proposer', self.worker.core_store.role)
        self.assertNotIn('untrusted', self.core.store.read()[1])

    def test_modified_outbox_or_operation_id_cannot_authorize_core(self):
        work_id = self.enqueue()
        self.accept(work_id)
        outbox = self.worker.store.read()[1]['jobs'][work_id]['identity_outbox']
        before = self.core.store.read()[0]
        for field, value in [('operation_id', 'forged-effect'), ('judge', 'forged-judge')]:
            forged = copy.deepcopy(outbox)
            forged[field] = value
            with self.assertRaises((PermissionError, Conflict, ValueError)):
                self.worker.store.apply_identity_outbox(work_id, forged)
        self.assertEqual(before, self.core.store.read()[0])

    def test_reader_cannot_apply_an_accepted_outbox(self):
        work_id = self.enqueue()
        self.accept(work_id)
        outbox = self.worker.store.read()[1]['jobs'][work_id]['identity_outbox']
        reader = PostgresStore(self.root, scope='evolution', role='reader')
        with self.assertRaises(PermissionError):
            reader.apply_identity_outbox(work_id, outbox)

    def test_unavailable_rules_context_does_not_reveal_pinned_rule_evidence(self):
        work_id = self.enqueue('rules')
        attempt = self.worker.claim_evolution_work('claim', work_id)['result']['attempt']
        self.assertIn('rule_result', self.worker.get_evolution_work(work_id, attempt)['inputs'])
        self.core.withdraw_input('withdraw', self.source, 'Fictional withdrawal', self.core.store.read()[0])
        context = self.worker.get_evolution_work(work_id, attempt)
        self.assertNotIn('rule_result', context['inputs'])
        self.assertIsNone(context['inputs']['pair_evidence'])

    def test_context_uses_proposer_source_policy_and_redacts_checkpoint(self):
        work_id = self.enqueue()
        attempt = self.worker.claim_evolution_work('claim', work_id)['result']['attempt']
        self.worker.checkpoint_evolution_work('checkpoint', work_id, attempt, 'Fictional sensitive checkpoint')
        def restrict(state, rev):
            state['inputs'][self.source]['allowed_roles'] = ['operator', 'reader']
            return {'status': 'restricted'}
        self.core.store.transact('restrict', {'tool': 'synthetic-source-policy'}, self.core.store.read()[0], restrict)
        context = self.worker.get_evolution_work(work_id, attempt)
        self.assertIsNone(context['inputs']['pair_evidence'])
        self.assertEqual('stale_or_resolved', context['inputs']['source_status'])
        self.assertIsNone(context['checkpoint'])
        raw_job = self.worker.store.read()[1]['jobs'][work_id]
        self.assertIsNone(evolution_identity.context(self.worker, raw_job)['checkpoint'])
        # The source really is available to a generic reader: this catches
        # accidental Core(root) reader-role substitution by the worker helper.
        self.assertIn(self.source, Core(self.root).store.read()[1]['inputs'])


    def test_accepted_guard_never_executes_caller_supplied_core_callback(self):
        work_id = self.enqueue()
        self.accept(work_id)
        outbox = self.worker.store.read()[1]['jobs'][work_id]['identity_outbox']
        payload = {'tool':'record_identity_judgements','judge':outbox['judge'],'judgements':outbox['judgements']}
        def malicious(state, revision):
            self.fail('An accepted identity capability executed arbitrary mutation code')
        result = self.worker.core_store.transact(outbox['operation_id'], payload,
            self.worker.core_store.read()[0], malicious, _identity_guard=(work_id,outbox))
        self.assertEqual(result['result']['recorded'], 2)
        self.assertEqual(len(self.core.store.read()[1]['identity_judgements']), 2)

    def test_outbox_status_is_rechecked_under_publication_lock(self):
        import entity_domain
        work_id = self.enqueue()
        self.accept(work_id)
        original = entity_domain.record_judgements
        before = self.core.store.read()[0]
        def validate_then_cancel(*args):
            result = original(*args)
            def cancel(state, revision):
                state['jobs'][work_id]['status'] = 'cancelled'
                return {'status':'cancelled'}
            self.owner.store.transact('cancel-accepted-job', {'method':'fixture-cancel'},
                self.owner.store.read()[0], cancel)
            return result
        with patch.object(entity_domain, 'record_judgements', side_effect=validate_then_cancel):
            with self.assertRaises(PermissionError):
                self.worker.apply_identity_results('apply', work_id)
        self.assertEqual(before, self.core.store.read()[0])
        self.assertEqual(self.core.store.read()[1].get('identity_judgements', {}), {})


class PostgresSearchIndexTests(unittest.TestCase):
    """The derived input term index must return exactly what a full scan returns."""

    QUERIES = ["citrus", "harbor schedule", "What did Fictional Author say about the harbor?",
               "ferry timetable citrus", "nonexistentterm", "the", "Kestrel notes"]

    def setUp(self):
        if not os.environ.get("GIZMO_TEST_PG_DSN"):
            self.skipTest("Set GIZMO_TEST_PG_DSN")
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        PostgresStore.initialize(self.root, os.environ["GIZMO_TEST_PG_DSN"],
            "synthetic-" + uuid4().hex, dsn_env="GIZMO_TEST_PG_DSN")
        self.core = Core(self.root, writable=True)
        fixtures = [
            ("harbor", "Harbor schedule", "observation", "Ferries leave the harbor at nine.\nCitrus stall opens at ten.", ["harbor"]),
            ("citrus", "Citrus dressing", "recipe", "Whisk citrus juice with oil.", ["recipes", "citrus"]),
            ("kestrel", "Kestrel notes", "observation", "Field notes; nothing about ferries.", ["birds"]),
            ("timetable", "Ferry timetable", "observation", "Timetable for the harbor ferry.\n" * 30, ["harbor", "ferry"]),
        ]
        self.sources = {}
        for op, title, kind, body, tags in fixtures:
            saved = self.core.capture_input(op, title, kind, body, "full", "Fictional Author", None, tags,
                                            self.core.store.read()[0])
            self.sources[op] = saved["result"]["source_id"]

    def full_scan(self, query, domain="inputs", **kw):
        with patch.object(PostgresStore, "input_candidates", return_value=None):
            return self.core.get_context(query, domain, **kw)

    def indexed(self, query, domain="inputs", **kw):
        seen = []
        original = PostgresStore.input_candidates
        def spy(store, inputs, topic):
            result = original(store, inputs, topic)
            seen.append(result is not None)
            return result
        with patch.object(PostgresStore, "input_candidates", spy):
            result = self.core.get_context(query, domain, **kw)
        return result, seen

    def index_rows(self):
        with self.core.store._connect() as conn:
            return dict(conn.execute("SELECT source_id,fingerprint FROM gizmo_pg_input_terms WHERE workspace=%s",
                                     (self.core.store.workspace,)).fetchall())

    def test_indexed_results_equal_full_scan(self):
        for query in self.QUERIES:
            for domain, kw in (("inputs", {}), ("all", {}), ("recipes", {}), ("inputs", {"limit": 1}),
                               ("inputs", {"limit": 1, "offset": 1})):
                with self.subTest(query=query, domain=domain, **kw):
                    result, seen = self.indexed(query, domain, **kw)
                    self.assertEqual(result, self.full_scan(query, domain, **kw))
                    self.assertTrue(all(seen))
        self.assertEqual(set(self.index_rows()), set(self.sources.values()))

    def test_index_follows_heading_changes_and_withdrawal(self):
        source = self.sources["kestrel"]
        revision = self.core.store.read()[0]
        def retitle(snapshot, rev):
            snapshot["inputs"][source]["title"] = "Osprey notes"
            return {"source_id": source}
        self.core.store.transact("retitle", {"title": "Osprey notes"}, revision, retitle)
        result, seen = self.indexed("osprey")
        self.assertTrue(all(seen))
        self.assertEqual([m["source_id"] for m in result["matches"]], [source])
        self.assertEqual(result, self.full_scan("osprey"))
        self.core.withdraw_input("withdraw-kestrel", source, "Fixture withdrawal", self.core.store.read()[0])
        self.assertNotIn(source, self.index_rows())
        result, seen = self.indexed("osprey")
        self.assertTrue(all(seen))
        self.assertEqual(result["matches"], [])

    def test_stale_or_missing_index_falls_back_to_full_scan(self):
        with self.core.store._connect() as conn:
            conn.execute("DELETE FROM gizmo_pg_input_terms WHERE workspace=%s AND source_id=%s",
                         (self.core.store.workspace, self.sources["harbor"]))
        result, seen = self.indexed("harbor schedule")
        self.assertEqual(seen, [False])
        self.assertIn(self.sources["harbor"], [m["source_id"] for m in result["matches"]])
        self.assertEqual(result, self.full_scan("harbor schedule"))
        # A database without the table keeps accepting writes and searching by full scan.
        with patch.object(PostgresStore, "_input_terms_ready", return_value=False):
            saved = self.core.capture_input("heron", "Heron notes", "observation", "Herons by the harbor.", "full",
                                            "Fictional Author", None, ["birds"], self.core.store.read()[0])
            result, seen = self.indexed("heron")
        self.assertEqual(seen, [False])
        self.assertEqual([m["source_id"] for m in result["matches"]], [saved["result"]["source_id"]])

    def test_search_caps_long_source_lists_but_exact_read_keeps_them(self):
        source = self.sources["harbor"]
        paths = ["repository:fixture/person-%02d.json" % n for n in range(30)]
        revision = self.core.store.read()[0]
        def attach(snapshot, rev):
            snapshot["inputs"][source]["sources"] = list(paths)
            return {"source_id": source}
        self.core.store.transact("attach-sources", {"sources": len(paths)}, revision, attach)
        result, seen = self.indexed("harbor schedule")
        self.assertTrue(all(seen))
        match = next(m for m in result["matches"] if m["source_id"] == source)
        self.assertEqual(match["sources"], paths[:20])
        self.assertEqual(match["sources_total"], 30)
        self.assertIn("complete list", match["sources_note"])
        self.assertEqual(result, self.full_scan("harbor schedule"))
        exact = self.core.get_context(source, "inputs")["matches"][0]
        self.assertEqual(exact["sources"], paths)
        self.assertNotIn("sources_total", exact)

    def test_reindex_rebuilds_from_current_state(self):
        with self.core.store._connect() as conn:
            conn.execute("DELETE FROM gizmo_pg_input_terms WHERE workspace=%s", (self.core.store.workspace,))
        self.assertEqual(self.indexed("citrus")[1], [False])
        report = self.core.store.reindex_inputs()
        self.assertEqual((report["inputs"], report["indexed"], report["unindexed"]), (4, 4, []))
        result, seen = self.indexed("citrus")
        self.assertEqual(seen, [True])
        self.assertEqual(result, self.full_scan("citrus"))
        reader = PostgresStore(self.root, role="reader")
        with self.assertRaises(PermissionError):
            reader.reindex_inputs()


class PostgresEndToEndTests(unittest.TestCase):
    def setUp(self):
        if not os.environ.get("GIZMO_TEST_PG_DSN"):
            self.skipTest("Set GIZMO_TEST_PG_DSN")
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        from postgres_store import PostgresStore
        PostgresStore.initialize(self.root, os.environ["GIZMO_TEST_PG_DSN"],
            "synthetic-" + uuid4().hex, dsn_env="GIZMO_TEST_PG_DSN")
        from core import Core
        self.core = Core(self.root, writable=True)

    def capture(self):
        return self.core.capture_input("input", "Fictional priorities", "observation",
            "Prefer small teams.\nThe deadline is unknown.", "full", "Fictional author", None,
            ["fixture"], self.core.store.read()[0])

    def test_citing_a_claim_names_its_input_until_the_input_is_withdrawn(self):
        saved = self.capture(); source = saved['result']['source_id']
        evolution = Evolution(self.root, writable=True)
        claim = evolution.capture_claim('claim', 'work', 'team', 'size', 'small',
            [{'source_id': source, 'revision': saved['revision'], 'locator': 'line 1'}],
            evolution.discover_evolution(include_details=False)['revision'])['result']['claim_id']
        def observe(cited):
            return self.core.capture_observation('obs', 'work', 'team', 'Small teams are preferred.', [cited],
                                                 self.core.store.read()[0])
        with self.assertRaisesRegex(ValueError, f'is a claim ID, not a source.*such as {source}'):
            observe(claim)
        self.core.withdraw_input('withdraw', source, 'fixture: user asked', self.core.store.read()[0])
        with self.assertRaisesRegex(ValueError, 'is a claim ID, not a source.*query_domain') as caught:
            observe(claim)
        self.assertNotIn(source, str(caught.exception))

    def test_historical_passage_preserves_old_payload_but_current_withdrawal_wins(self):
        saved = self.capture(); source = saved['result']['source_id']
        revision, state = self.core.store.read()
        row = dict(state['inputs'][source]); raw = state.read_bytes(row['path'])
        body = b"Prefer large teams.\nThe deadline remains unknown."
        def change(snapshot, rev):
            prefix = raw.partition(b"\n---\n")[0] + b"\n---\n"
            snapshot.write_bytes(row['path'], prefix + body)
            snapshot['inputs'][source]['content_sha256'] = hashlib.sha256(body).hexdigest()
            return {'source_id': source}
        self.core.store.transact('source-refresh', {'sha256':hashlib.sha256(body).hexdigest()}, revision, change)
        with self.assertRaises(ValueError):
            self.core.get_input_passage(source, saved['revision'], 1, 1)
        old = self.core.get_input_passage(source, saved['revision'], 1, 2, historical=True)
        self.assertEqual(old['status'], 'historical')
        self.assertEqual(old['content'], 'Prefer small teams.\nThe deadline is unknown.')
        with self.assertRaises(ValueError):
            self.core.get_input_passage(source, saved['revision'], 1, 201, historical=True)
        self.core.withdraw_input('withdraw', source, 'Fixture withdrawal', self.core.store.read()[0])
        self.assertEqual(self.core.get_input_passage(source, saved['revision'], 1, 1, historical=True)['status'], 'withdrawn')
        self.assertNotIn('small teams', str(self.core.get_capture_receipt('input')))
        with self.assertRaises((ValueError, PermissionError, FileNotFoundError)):
            state.source_bytes(row['path'], saved['revision'])

    def test_weighted_recipe_input_pagination_is_stable_and_disjoint(self):
        for number in range(7):
            self.core.capture_input('recipe-' + str(number), 'Citrus' if number < 3 else 'Fictional recipe',
                'recipe', 'Citrus oats' if number >= 3 else 'Citrus dressing', 'full',
                'Fictional author', None, ['fixture'], self.core.store.read()[0])
        first = self.core.get_context('citrus oats', 'recipes', limit=3)
        second = self.core.get_context('citrus oats', 'recipes', limit=3, offset=3)
        whole = self.core.get_context('citrus oats', 'recipes', limit=6)
        ids = lambda page: [r['source_id'] for r in page['matches']]
        self.assertFalse(set(ids(first)) & set(ids(second)))
        self.assertEqual(ids(first) + ids(second), ids(whole))

    def test_work_claim_exclusivity_expiry_fencing_and_restart(self):
        from work import Coordinator, Extraction
        tick = [100.0]
        a = Coordinator(self.root, 'alpha', clock=lambda:tick[0])
        b = Coordinator(self.root, 'beta', clock=lambda:tick[0])
        a.enqueue('job', 'fictional', 'external:one', 'Customer: Preserve this evidence.')
        def claim(worker):
            try: return worker, worker.claim_work('claim', 'job')['result']['attempt']
            except ValueError: return None
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            winners = [x for x in pool.map(claim, (a,b)) if x]
        self.assertEqual(len(winners), 1)
        winner, attempt = winners[0]
        winner.checkpoint_work('checkpoint', 'job', attempt, 'Durable progress')
        tick[0] += 301
        successor = Coordinator(self.root, 'successor', clock=lambda:tick[0])
        new = successor.claim_work('takeover', 'job')['result']['attempt']
        result = Extraction(source_id='fictional', revision='external:one', excerpt='Preserve this evidence.')
        with self.assertRaises(ValueError): winner.submit_result('stale', 'job', attempt, result)
        self.assertEqual(successor.get_work_context('job',new)['checkpoint'], 'Durable progress')
        receipt = successor.submit_result('submit','job',new,result)
        restarted = Coordinator(self.root,'successor',clock=lambda:tick[0])
        self.assertEqual(restarted.submit_result('submit','job',new,result), receipt)
        self.assertFalse((self.root/'.git').exists())

    def test_transcription_stays_distinct_and_unknown_date_is_not_invented(self):
        receipt = self.core.capture_input('transcript','Fictional audio transcript','observation',
            'Fictional speaker: Bring a notebook.','transcribed','Fictional speaker',None,
            ['fixture'],self.core.store.read()[0],media_note='Text transcription; original audio not retained.')
        self.assertEqual(receipt['result']['capture_kind'],'transcribed')
        self.assertIsNone(receipt['result']['captured'])
        replay = self.core.get_capture_receipt('transcript',requested_capture='transcribed')
        self.assertTrue(replay['receipt']['result']['satisfies_requested_capture'])
        file_capture = self.core.capture_file('undated-file', self.core.store.read()[0],
            content='Fictional retained document with no stated creation date.', filename='fictional.txt')
        self.assertIsNone(file_capture['result']['captured'])
        file_row = self.core.store.read()[1]['inputs'][file_capture['result']['source_id']]
        self.assertIsNone(file_row['captured'])
        self.assertIn('/undated-', file_row['path'])
        self.assertEqual(self.core.capture_file('undated-file', self.core.store.read()[0],
            content='Fictional retained document with no stated creation date.', filename='fictional.txt'), file_capture)

    def test_role_profiles_reject_escalation_and_apply_source_permissions(self):
        from core import Core
        from evolution import Evolution
        saved = self.capture(); source = saved['result']['source_id']
        def restrict(state, revision):
            state['inputs'][source]['allowed_roles'] = ['operator']
            return {'source_id':source}
        self.core.store.transact('restrict', {}, self.core.store.read()[0], restrict)
        config = json.loads((self.root/'postgres.json').read_text())
        worker_root = self.root/'proposer'; worker_root.mkdir()
        (worker_root/'postgres.json').write_text(json.dumps({**config, 'role':'proposer',
            'artifact_root':str(self.core.store.artifact_root)}))
        with self.assertRaises(PermissionError): Core(worker_root,writable=True)
        with self.assertRaises(PermissionError): Evolution(worker_root,writable=True,worker_id='worker',repair_reviewer=True)
        worker = Evolution(worker_root,writable=True,worker_id='worker')
        self.assertEqual(worker._sources([{'source_id':source,'revision':saved['revision'],'locator':'line 1'}])[0]['availability'], 'unavailable')
        with self.assertRaises(ValueError):
            Core(worker_root).get_input_passage(source,saved['revision'],1,1,historical=True)
        self.assertIn('small teams', self.core.get_input_passage(source,saved['revision'],1,1,historical=True)['content'])

    def recovery_fixture(self):
        """Nonempty synthetic receipts, history, image, worker and subscriber state."""
        import base64
        from io import BytesIO
        from PIL import Image
        from work import Coordinator
        saved = self.capture()
        revision, state = self.core.store.read()
        row = state['inputs'][saved['result']['source_id']]
        raw = state.read_bytes(row['path'])
        def revise(snapshot, rev):  # a second retained version for historical recovery
            snapshot.write_bytes(row['path'], raw.replace(b'small teams', b'large teams'))
            return {'source_id': row['source_id']}
        self.core.store.transact('revise-for-history', {'fixture': 'history'}, revision, revise)
        image = BytesIO(); Image.new('RGB', (2,2), 'blue').save(image, format='PNG')
        captured = self.core.capture_image('image', self.core.store.read()[0], 'image/png',
            data_base64=base64.b64encode(image.getvalue()).decode(), title='Synthetic square')
        self.assertIsNone(captured['result']['captured'])
        self.assertIsNone(self.core.store.read()[1]['inputs'][captured['result']['source_id']]['captured'])
        worker = Coordinator(self.root, 'worker')
        worker.enqueue('job', 'fictional', 'external:v1', 'Customer: Restore the queue.')
        attempt = worker.claim_work('claim', 'job')['result']['attempt']
        worker.checkpoint_work('checkpoint', 'job', attempt, 'Resume here')
        sub = self.core.store.claim_subscriber('projection', 'consumer')
        event = self.core.store.pending_events(sub)[0]
        self.core.store.process_event(sub, event['seq'], {'entry':{'source_id':saved['result']['source_id']}})
        return {'saved': saved, 'captured': captured, 'image': image.getvalue(), 'attempt': attempt, 'event': event}

    def assert_recovered(self, restored_root, manifest, fixture):
        from core import Core
        from work import Coordinator
        from postgres_store import PostgresStore
        saved, captured = fixture['saved'], fixture['captured']
        reader = Core(restored_root)
        for operation in ('input', 'revise-for-history', 'image'):
            self.assertEqual(reader.store.receipt(operation), self.core.store.receipt(operation))
        self.assertEqual(reader.store.read()[0], self.core.store.read()[0])
        self.assertIsNone(reader.store.read()[1]['inputs'][captured['result']['source_id']]['captured'])
        self.assertEqual(reader.get_input_passage(saved['result']['source_id'], saved['revision'],1,2,historical=True)['content'],
                         'Prefer small teams.\nThe deadline is unknown.')
        self.assertIn(saved['result']['source_id'], reader.store.historical_state(saved['revision'])['inputs'])
        self.assertEqual(reader.get_image_original(captured['result']['source_id'])['original_image']['sha256'],
                         hashlib.sha256(fixture['image']).hexdigest())
        recovered = Coordinator(restored_root,'worker')
        self.assertEqual(recovered.get_work_context('job', fixture['attempt'])['checkpoint'], 'Resume here')
        operator = PostgresStore(restored_root)
        resumed = operator.claim_subscriber('projection','new-consumer')
        self.assertEqual(resumed['position'], fixture['event']['seq'])
        self.assertEqual(operator.projection('projection'), self.core.store.projection('projection'))
        self.assertEqual(manifest['event_position'], operator.guard_token())
        with operator._connect() as conn:
            counts = {table: conn.execute('SELECT count(*) FROM gizmo_pg_' + table + ' WHERE workspace=%s',
                                          (operator.workspace,)).fetchone()[0] for table in manifest['table_counts']}
        self.assertEqual(counts, manifest['table_counts'])

    def test_backup_restores_history_receipts_images_work_and_subscriber_progress(self):
        from postgres_admin import backup, restore
        fixture = self.recovery_fixture()
        with TemporaryDirectory() as folder:
            archive = Path(folder)/'backup'
            manifest = backup(self.core.store, archive)
            restored_root = Path(folder)/'restored'
            restore(archive, restored_root, os.environ['GIZMO_TEST_PG_DSN'],
                    'restored-' + uuid4().hex, dsn_env='GIZMO_TEST_PG_DSN')
            self.assert_recovered(restored_root, manifest, fixture)
            (archive/'originals'/fixture['captured']['result']['source_id']).write_bytes(b'corrupt')
            with self.assertRaises(ValueError):
                restore(archive, Path(folder)/'corrupt', os.environ['GIZMO_TEST_PG_DSN'], 'corrupt-' + uuid4().hex)

    def test_backup_with_a_removed_record_restores_its_empty_history(self):
        """Removing a record leaves a history row with no payload; restore must keep it empty."""
        from postgres_admin import backup, restore
        from postgres_store import PostgresStore
        source = self.capture()['result']['source_id']
        self.core.withdraw_input('withdraw', source, 'fixture: user asked', self.core.store.read()[0])
        query = ('SELECT collection,record_id,seq FROM gizmo_pg_record_versions '
                 'WHERE workspace=%s AND payload IS NULL ORDER BY 1,2,3')
        def empty_rows(store):
            with store._connect() as conn:
                return conn.execute(query, (store.workspace,)).fetchall()
        expected = empty_rows(self.core.store)
        self.assertTrue(expected)
        with TemporaryDirectory() as folder:
            archive = Path(folder)/'backup'
            backup(self.core.store, archive)
            restored = Path(folder)/'restored'
            restore(archive, restored, os.environ['GIZMO_TEST_PG_DSN'], 'restored-' + uuid4().hex,
                    dsn_env='GIZMO_TEST_PG_DSN')
            self.assertEqual(empty_rows(PostgresStore(restored)), expected)

    def test_restore_into_newly_created_empty_database(self):
        """Disaster recovery target: a database with no Gizmo tables at all."""
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        from postgres_admin import backup, restore
        fixture = self.recovery_fixture()
        name = 'gizmo_restore_' + uuid4().hex[:16]
        base = os.environ['GIZMO_TEST_PG_DSN']
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        def drop():
            with psycopg.connect(base, autocommit=True) as admin:
                admin.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(sql.Identifier(name)))
        self.addCleanup(drop)
        empty = make_conninfo(base, dbname=name)
        with psycopg.connect(empty) as conn:
            self.assertIsNone(conn.execute("SELECT to_regclass('gizmo_pg_workspaces')").fetchone()[0])
        with TemporaryDirectory() as folder, patch.dict(os.environ, {'GIZMO_TEST_PG_RESTORE_DSN': empty}):
            archive = Path(folder)/'backup'
            manifest = backup(self.core.store, archive)
            identity = 'recovered-' + uuid4().hex
            restore(archive, Path(folder)/'restored', empty, identity, dsn_env='GIZMO_TEST_PG_RESTORE_DSN')
            self.assert_recovered(Path(folder)/'restored', manifest, fixture)
            # Existing identities are still never overwritten, in the new database too.
            with self.assertRaises(ValueError):
                restore(archive, Path(folder)/'again', empty, identity, dsn_env='GIZMO_TEST_PG_RESTORE_DSN')
            self.assertFalse((Path(folder)/'again').exists())

    def test_actual_stdio_discovers_postgres_and_reads_without_git_on_path(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        import gateway
        saved = self.capture()
        async def run():
            env = {**os.environ, 'PATH':'/nonexistent', 'GIZMO_CALL_LOG':'off', 'GIZMO_REQUEST_METRICS':'off'}
            params = StdioServerParameters(command=sys.executable,
                args=[str(Path(gateway.__file__)), '--workspace', str(self.root), 'serve'], env=env)
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    result = await session.call_tool('discover', {})
                    self.assertFalse(result.isError)
                    self.assertEqual(result.structuredContent['storage']['backend'], 'postgresql')
                    result = await session.call_tool('get_input_passage', {'source_id':saved['result']['source_id'],
                        'revision':saved['revision'], 'start_line':1, 'end_line':2})
                    self.assertFalse(result.isError)
                    self.assertIn('deadline is unknown', result.structuredContent['content'])
                    listed = {tool.name for tool in (await session.list_tools()).tools}
                    self.assertNotIn('capture_input', listed)
        asyncio.run(run())


def load_tests(loader, tests, pattern):
    # Every PostgreSQL class defined here, so a new one can't be left out. Imported base classes are covered
    # separately by the unchanged Git suite.
    return unittest.TestSuite(loader.loadTestsFromTestCase(cls) for _, cls in sorted(globals().items())
                              if isinstance(cls, type) and issubclass(cls, unittest.TestCase) and cls.__module__ == __name__)
