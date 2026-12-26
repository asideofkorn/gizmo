"""What a withdrawal reaches: every derived record that cites a withdrawn source is listed as affected, computed
at read. Fictional data only. The tables run on the Git store; test_postgres_runtime runs them on PostgreSQL."""
import json
import pathlib
import re
import unittest
from unittest.mock import patch
import uuid

import core as core_module
import test_source_trust
from test_claim_updates import VALUE

KINDS = {
    'observation': lambda core, *a: core.capture_observation(*a),
    'decision': lambda core, *a: core.record_decision(*a, status='proposed', proposed_by='Fixture agent'),
    'feedback': lambda core, *a: core.record_feedback(*a),
    'outcome': lambda core, *a: core.report_outcome(*a),
    'improvement_proposal': lambda core, *a: core.propose_improvement(*a),
}
SECRET = 'Fictional detail that only the withdrawn note held'
TASK = 'Fictional errand that only the withdrawn note held'
KEPT = 'Fictional detail the kept note still supports'
# Operation IDs as clients make them: an exact ID query takes a different path for the hex-shaped ones.
ID_SHAPES = {
    'short': lambda n: f'op-{n}',
    'hex': lambda n: uuid.uuid4().hex,
    'uuid': lambda n: str(uuid.uuid4()),
    'dated': lambda n: f'op-2026-11-30-{uuid.uuid4().hex[:12]}',
}


class Fixture(test_source_trust.Fixture):
    def record(self, kind, sources, text=SECRET):
        made = KINDS[kind](self.core, self.op(), 'library', f'Atlas {kind}', text, sources, self.head())
        return made['result']['source_id']

    def found(self, query):
        return self.core.get_context(query)['matches']

    def raw_events(self):
        """What is stored. On PostgreSQL the reader's view withholds affected records, so read the rows."""
        store = self.core.store
        if getattr(store, 'is_postgres', False):
            with store._connect() as conn:
                rows = conn.execute("SELECT record_id,payload FROM gizmo_pg_records WHERE workspace=%s AND scope=%s "
                                    "AND collection='events'", (store.workspace, store.scope)).fetchall()
            return {key: payload for key, payload in rows}
        return dict(store.read()[1].get('events', {}))


class RecordTable(Fixture, unittest.TestCase):
    """withdrawn or not × each Core record type × each read (exact ID, the withdrawn source's ID, a topic search)."""

    def test_each_record_type_says_whether_its_support_was_withdrawn(self):
        for kind in KINDS:
            with self.subTest(kind):
                kept, gone, other = (self.save(f'Fictional {kind} note {n}.', trust='untrusted') for n in range(3))
                only = self.record(kind, [gone['source_id']])
                partly = self.record(kind, [gone['source_id'], other['source_id']])
                untouched = self.record(kind, [kept['source_id']])
                before = self.raw_events()
                # Not withdrawn: every record reads in full.
                for record in (only, partly, untouched):
                    self.assertEqual(self.found(record)[0]['text'], SECRET)
                self.withdraw(gone)
                # Nothing stored changed.
                self.assertEqual({k: before[k] for k in (only, partly, untouched)},
                                 {k: v for k, v in self.raw_events().items() if k in (only, partly, untouched)})
                shown = self.found(only)[0]
                self.assertEqual((shown['affected_by_withdrawal'], shown['support']),
                                 (True, {'status': 'support_withdrawn', 'withdrawn_sources': [gone['source_id']],
                                         'remaining_sources': []}))
                shown = self.found(partly)[0]
                self.assertEqual(shown['support'], {'status': 'partly_withdrawn', 'withdrawn_sources': [gone['source_id']],
                                                    'remaining_sources': [other['source_id']]})
                for record in (only, partly):
                    shown = self.found(record)[0]
                    self.assertEqual((shown['content_withheld'], shown['kind']), (True, self.raw_events()[record]['kind']))
                    self.assertNotIn(SECRET, json.dumps(shown))
                self.assertEqual(self.found(untouched)[0]['text'], SECRET)
                self.assertNotIn('affected_by_withdrawal', self.found(untouched)[0])
                # Asking for the withdrawn source lists what it reached.
                reached = {row['source_id'] for row in self.found(gone['source_id']) if row.get('affected_by_withdrawal')}
                self.assertEqual(reached, {only, partly})
                # A topic search no longer serves the affected text.
                self.assertFalse([row for row in self.found(f'Atlas {kind} fictional detail')
                                  if row.get('source_id') in (only, partly) and 'text' in row])

    def test_a_chain_of_records_and_a_withdrawn_record_are_reached(self):
        gone, other = self.save('Fictional note A.'), self.save('Fictional note B.')
        first = self.record('observation', [gone['source_id']])
        second = self.record('observation', [first])
        mixed = self.record('observation', [first, other['source_id']])
        third = self.record('observation', [mixed])
        self.withdraw(gone)
        self.assertEqual(self.found(second)[0]['support']['status'], 'support_withdrawn')
        self.assertEqual(self.found(second)[0]['support']['withdrawn_sources'], [first])
        self.assertEqual(self.found(mixed)[0]['support']['status'], 'partly_withdrawn')
        shown = self.found(third)[0]['support']
        self.assertEqual((shown['status'], shown['partly_withdrawn_sources']), ('partly_withdrawn', [mixed]))
        # Withdrawing a record reaches what cites it, the same way.
        base = self.record('observation', [other['source_id']])
        cites = self.record('observation', [base])
        self.core.withdraw_record(self.op(), base, 'Fictional withdrawal', self.head())
        self.assertEqual(self.found(cites)[0]['support'], {'status': 'support_withdrawn', 'withdrawn_sources': [base],
                                                           'remaining_sources': []})

    def test_saving_again_from_the_remaining_support_gives_a_readable_record(self):
        gone, other = self.save('Fictional note A.'), self.save('Fictional note B.')
        partly = self.record('observation', [gone['source_id'], other['source_id']])
        self.withdraw(gone)
        self.assertIn('remaining sources', self.found(partly)[0]['restore'])
        again = self.record('observation', [other['source_id']], text='Fictional fact from note B.')
        shown = self.found(again)[0]
        self.assertEqual(shown['text'], 'Fictional fact from note B.')
        self.assertNotIn('affected_by_withdrawal', shown)
        self.assertTrue(self.found(partly)[0]['affected_by_withdrawal'])


class ClaimTable(Fixture, unittest.TestCase):
    """withdrawn or not × claim and proposed claim change, in query_domain and get_context."""

    def test_a_claim_says_which_support_is_gone(self):
        self.loan()
        gone, other = self.save('Fictional note A.'), self.save('Fictional note B.')
        only = self.agent.capture_claim(self.op(), 'library', 'Atlas one', 'loan', VALUE, [gone], self.rev())['result']['claim_id']
        partly = self.agent.capture_claim(self.op(), 'library', 'Atlas two', 'loan', VALUE, [gone, other],
                                          self.rev())['result']['claim_id']
        untouched = self.agent.capture_claim(self.op(), 'library', 'Atlas three', 'loan', VALUE, [other],
                                             self.rev())['result']['claim_id']
        stored = json.dumps({k: self.row(k) for k in (only, partly, untouched)}, sort_keys=True)
        self.withdraw(gone)
        view = self.view()
        gaps = {gap['claim_id']: gap for gap in view['gaps']}
        self.assertEqual(gaps[only]['support'], {'status': 'support_withdrawn', 'withdrawn_sources': [gone['source_id']],
                                                 'remaining_sources': []})
        self.assertEqual(gaps[partly]['support'], {'status': 'partly_withdrawn', 'withdrawn_sources': [gone['source_id']],
                                                   'remaining_sources': [other['source_id']]})
        self.assertTrue(all(gaps[k]['content_withheld'] and 'value' not in gaps[k] for k in (only, partly)))
        self.assertIn(untouched, [m['claim_id'] for m in view['matches'] + view['provisional']])
        self.assertEqual(json.dumps({k: self.row(k) for k in (only, partly, untouched)}, sort_keys=True), stored)
        by_id = [m for m in self.found(only) if m.get('claim_id') == only]
        self.assertEqual(by_id[0]['support']['status'], 'support_withdrawn')
        reached = {m.get('claim_id') for m in self.found(gone['source_id']) if m.get('affected_by_withdrawal')}
        self.assertLessEqual({only, partly}, reached)

    def test_a_proposed_change_on_withdrawn_evidence_is_listed_and_cannot_be_accepted(self):
        claim = self.loan()
        gone = self.save('Fictional note: ready.')
        proposal = self.propose(claim, {'stage': 'ready'}, gone)['proposal_id']
        self.assertEqual([p['proposal_id'] for p in self.view()['proposed']], [proposal])
        self.withdraw(gone)
        view = self.view()
        self.assertEqual(view['proposed'], [])
        shown, = view['proposed_affected']
        self.assertEqual((shown['proposal_id'], shown['support']['status'], shown['can_accept'], shown['content_withheld']),
                         (proposal, 'support_withdrawn', False, True))
        self.assertNotIn('changes', shown)
        words = self.words('trusted')
        self.unchanged(lambda: self.reply(proposal, approval=words))


class ReachTable(Fixture, unittest.TestCase):
    """The review of this change: every reader of a citation judges it the same way, and no write serves what reads
    withhold. Both stores."""

    def test_a_claim_citing_an_affected_record_is_affected_too(self):
        self.loan()
        gone, kept = self.save('Fictional note A.'), self.save('Fictional note B.')
        only = self.record('observation', [gone['source_id']])
        partly = self.record('observation', [gone['source_id'], kept['source_id']])
        binding = lambda record: {'source_id': record, 'revision': self.head(), 'locator': 'line 1'}
        on_only = self.agent.capture_claim(self.op(), 'library', 'Atlas only', 'loan', VALUE, [binding(only)],
                                           self.rev())['result']['claim_id']
        on_partly = self.agent.capture_claim(self.op(), 'library', 'Atlas partly', 'loan', VALUE,
                                             [binding(partly), kept], self.rev())['result']['claim_id']
        self.withdraw(gone)
        view = self.view()
        readable = [m['claim_id'] for m in view['matches'] + view['provisional']]
        self.assertNotIn(on_only, readable); self.assertNotIn(on_partly, readable)
        gaps = {gap['claim_id']: gap for gap in view['gaps']}
        self.assertEqual(gaps[on_only]['support'], {'status': 'support_withdrawn', 'withdrawn_sources': [only],
                                                    'remaining_sources': []})
        self.assertEqual(gaps[on_partly]['support'], {'status': 'partly_withdrawn', 'withdrawn_sources': [],
                                                      'remaining_sources': [kept['source_id']],
                                                      'partly_withdrawn_sources': [partly]})
        # A claim saved later on the same record is judged the same way: affected, never read in full, as a claim
        # citing a withdrawn input is.
        again = self.agent.capture_claim(self.op(), 'library', 'Atlas again', 'loan', VALUE, [binding(only)],
                                         self.rev())['result']['claim_id']
        view = self.view()
        self.assertNotIn(again, [m['claim_id'] for m in view['matches'] + view['provisional']])
        self.assertEqual({g['claim_id']: g for g in view['gaps']}[again]['support']['status'], 'support_withdrawn')

    def test_no_write_returns_or_carries_forward_withheld_content(self):
        gone, kept = self.save('Fictional note A.'), self.save('Fictional note B.')
        partly = self.record('observation', [gone['source_id'], kept['source_id']])
        self.withdraw(gone)
        message = self.unchanged(lambda: self.core.correct_record(self.op(), partly, 'Fictional reason', self.head(),
                                                                   sources=[kept['source_id']]))
        self.assertNotIn(SECRET, message)
        self.unchanged(lambda: self.core.correct_record(self.op(), partly, 'Fictional reason', self.head(),
                                                         text='New fictional text.'))
        for row in self.found(partly):
            self.assertNotIn(SECRET, json.dumps(row))


class SharedIdTests(Fixture, unittest.TestCase):
    """An operation ID becomes its record's ID. Workspaces saved before that ID was checked can hold two records under
    one ID: what cites the ID rests on both. New saves refuse an ID that is taken."""

    def save_under(self, shared, sources, core=None):
        """An observation saved, as before the check, under an ID another record already has."""
        with patch.object(core_module, '_refuse_taken', lambda *_: None, create=True):
            return (core or self.core).capture_observation(shared, 'library', 'Atlas shared', SECRET, sources,
                                                           self.head())['result']['source_id']

    def test_what_cites_a_shared_id_rests_on_every_record_under_it(self):
        self.loan()
        gone, kept = self.save('Fictional note A.', trust='untrusted'), self.save('Fictional note B.', trust='untrusted')
        shared = self.core.capture_task(self.op(), kept['source_id'], kept['revision'], 'Fictional errand',
                                        self.head())['result']['task_id']
        self.assertEqual(self.save_under(shared, [gone['source_id']]), shared)
        citing = self.record('observation', [shared])
        claims = [self.agent.capture_claim(self.op(), 'library', f'Atlas {n}', 'loan', VALUE, [
            {'source_id': cited, 'revision': self.head(), 'locator': 'line 1'}], self.rev())['result']['claim_id']
            for n, cited in enumerate((shared, citing))]
        self.withdraw(gone)
        reads = [self.core.get_context(query) for query in (shared, citing, gone['source_id'], 'Atlas shared')]
        view = self.view()
        self.assertNotIn(SECRET, json.dumps([*reads, view, self.core.list_tasks()]))
        for row in (*reads[0]['matches'], *reads[1]['matches']):
            if row.get('kind') == 'observation':
                self.assertTrue(row['affected_by_withdrawal'])
        for record in (shared, citing):
            self.assertTrue(any(row.get('affected_by_withdrawal') for row in self.found(record)), record)
        self.assertFalse({row['claim_id'] for row in view['matches']} & set(claims))
        self.assertLessEqual(set(claims), {gap['claim_id'] for gap in view['gaps'] if gap.get('affected_by_withdrawal')})

    def test_a_save_refuses_an_id_another_record_has_and_a_retry_still_answers(self):
        note = self.save('Fictional note.', trust='untrusted')
        ids = {'input': note['source_id'],
               'entity': self.core.capture_entity(self.op(), 'Fictional Place', [note['source_id']],
                                                  self.head())['result']['entity_id'],
               'task': self.core.capture_task(self.op(), note['source_id'], note['revision'], 'Fictional errand',
                                              self.head())['result']['task_id']}
        gone = self.save('Fictional note, withdrawn.', trust='untrusted')
        self.withdraw(gone)
        ids['withdrawn input'] = gone['source_id']
        record = self.record('observation', [note['source_id']])
        for name, taken in ids.items():
            for save in (lambda: self.core.capture_observation(taken, 'library', 'Atlas', KEPT, [note['source_id']], self.head()),
                         lambda: self.core.correct_record(taken, record, 'Fictional reason', self.head(), text=KEPT)):
                with self.subTest(name):
                    before = self.head()
                    with self.assertRaisesRegex(ValueError, 'already the ID of a saved record'):
                        save()
                    self.assertEqual(self.head(), before)
        op = self.op()
        saved = [self.core.capture_observation(op, 'library', 'Atlas', KEPT, [note['source_id']], self.head())
                 for _ in range(2)]
        self.assertEqual(saved[0], saved[1])
        op, head = self.op(), self.head()
        corrected = [self.core.correct_record(op, record, 'Fictional reason', head, text=KEPT) for _ in range(2)]
        self.assertEqual(corrected[0], corrected[1])


class ReadPathMatrix(Fixture):
    """Every read path that can return a Core record's content or existence × each operation ID shape, on both
    stores: a record a withdrawal reached (directly, through a chain, or through its approval words), a task on the
    withdrawn note and a claim on the chain never show their content on any path; each is listed by its exact ID and
    under the withdrawn source's ID; a record the withdrawal did not reach still reads in full."""
    shape = None

    def op(self):
        self.n += 1
        return ID_SHAPES[self.shape](self.n)

    def build(self):
        self.loan()
        gone, kept = self.save('Fictional note A.', trust='untrusted'), self.save('Fictional note B.', trust='untrusted')
        label = f'Robin Fixture {self.shape}'
        handle = lambda: self.core.capture_entity(self.op(), label, [kept['source_id']], self.head(),
                                                  kind='person')['result']['entity_id']
        first, second = handle(), handle()
        observe = lambda sources, text: self.core.capture_observation(
            self.op(), 'library', 'Atlas observation', text, sources, self.head(), entities=[first, second]
        )['result']['source_id']
        ids = {'only': observe([gone['source_id']], SECRET), 'partly': observe([gone['source_id'], kept['source_id']], SECRET)}
        ids['chain'] = observe([ids['only']], SECRET)
        ids['untouched'] = observe([kept['source_id']], KEPT)
        words = self.ids(self.owner())
        ids['decision'] = self.core.record_decision(self.op(), 'library', 'Atlas decision', SECRET, [kept['source_id']],
                                                    self.head(), approval='explicit', **words)['result']['source_id']
        ids['task'] = self.core.capture_task(self.op(), gone['source_id'], gone['revision'], TASK,
                                             self.head())['result']['task_id']
        binding = {'source_id': ids['chain'], 'revision': self.head(), 'locator': 'line 1'}
        claim = self.agent.capture_claim(self.op(), 'library', 'Atlas chain', 'loan', VALUE, [binding],
                                         self.rev())['result']['claim_id']
        return gone['source_id'], words['approval_sources'][0], ids, claim, label

    def reads(self, gone, words, ids, claim, label):
        """(path, result) for every read path. Exact IDs are read for every record and the task."""
        core, agent = self.core, self.agent
        for name, key in ids.items():
            yield f'get_context exact ID ({name})', core.get_context(key)
            yield f'get_context exact ID in its domain ({name})', core.get_context(
                key, domain='tasks' if name == 'task' else 'library')
        yield 'get_context withdrawn source', core.get_context(gone)
        yield 'get_context withdrawn words', core.get_context(words)
        yield 'get_context text', core.get_context('Atlas fictional detail withdrawn note')
        yield 'get_context task text', core.get_context('fictional errand withdrawn note')
        yield 'get_context entities', core.get_context(label, domain='entities')
        yield 'get_context claim', core.get_context(claim)
        yield 'resolve_entity', core.resolve_entity(label)
        yield 'identity_questions', core.identity_questions(status='all')
        yield 'pending_identity', core.pending_identity('rules')
        yield 'discover', core.discover('Atlas fictional detail')
        yield 'list_tasks', core.list_tasks()
        yield 'list_tasks completed', core.list_tasks('completed')
        yield 'find_tasks text', core.find_tasks('fictional errand')
        yield 'find_tasks source', core.find_tasks(gone)
        yield 'get_input_passage', core.get_input_passage(gone, self.head(), 1, 1)
        yield 'query_domain', agent.query_domain('library')
        yield 'query_domain text', agent.query_domain('library', query='Atlas chain')
        yield 'get_claim_history', agent.get_claim_history(claim)
        yield 'discover_evolution', agent.discover_evolution('library')

    def check(self, shape):
        self.shape = shape
        gone, words, ids, claim, label = self.build()
        for name, key in ids.items():
            match = self.found(key)[0]
            self.assertEqual(match.get('task_id', match.get('source_id')), key)
            self.assertNotIn('affected_by_withdrawal', match)
        # Before withdrawal entity facts carry the text, so the identity paths below are a real test.
        self.assertIn(SECRET, json.dumps(self.core.identity_questions(status='all')))
        self.withdraw({'source_id': gone})
        self.core.withdraw_input(self.op(), words, 'Fictional withdrawal', self.head())
        affected = {name: key for name, key in ids.items() if name != 'untouched'}
        for path, result in self.reads(gone, words, ids, claim, label):
            with self.subTest(shape=shape, path=path):
                shown = json.dumps(result)
                self.assertNotIn(SECRET, shown)
                self.assertNotIn(TASK, shown)
        for name, key in affected.items():
            with self.subTest(shape=shape, exact=name):
                for domain in ('all', 'tasks' if name == 'task' else 'library'):
                    result = self.core.get_context(key, domain=domain)
                    self.assertEqual(result['status'], 'candidates')
                    match = result['matches'][0]
                    self.assertEqual((match.get('task_id', match.get('source_id')), match['affected_by_withdrawal'],
                                      match['content_withheld']), (key, True, True))
        listed = {row.get('task_id', row.get('source_id')) for row in self.found(gone)
                  if row.get('affected_by_withdrawal') and 'claim_id' not in row}
        self.assertEqual(listed, {ids['only'], ids['partly'], ids['chain'], ids['task']})
        self.assertIn(claim, {row.get('claim_id') for row in self.found(gone)})
        self.assertEqual({row.get('source_id') for row in self.found(words) if row.get('affected_by_withdrawal')},
                         {ids['decision']})
        # What the withdrawal did not reach reads in full on every path that shows content.
        self.assertEqual(self.found(ids['untouched'])[0]['text'], KEPT)
        self.assertIn(KEPT, json.dumps(self.core.identity_questions(status='all')))
        self.assertIn(KEPT, json.dumps(self.core.get_context(label, domain='entities')))
        self.assertNotIn(ids['task'], {row['task_id'] for row in self.core.list_tasks()['matches']})
        self.assertNotIn(claim, [m['claim_id'] for m in self.view()['matches'] + self.view()['provisional']])
        # A write on a withheld task or record is refused without serving it.
        for refused in (lambda: self.core.set_task_status(self.op(), ids['task'], 'completed', self.head()),
                        lambda: self.core.update_task(self.op(), ids['task'], 'Fictional reason', self.head(), title='New'),
                        lambda: self.core.correct_record(self.op(), ids['decision'], 'Fictional reason', self.head(),
                                                         text='New fictional text.')):
            self.assertNotIn(TASK, self.unchanged(refused))


for _shape in ID_SHAPES:
    setattr(ReadPathMatrix, f'test_{_shape}_ids', lambda self, shape=_shape: self.check(shape))
ReadPathMatrix = type('ReadPathMatrix', (ReadPathMatrix, unittest.TestCase), {'__module__': __name__})


class OneReaderView(unittest.TestCase):
    """The class, not the case: Core's read tools take their state from Core._read (the shared reader view) and
    entity views read records only through it, so a read path added later cannot skip the filter."""
    RUNTIME = pathlib.Path(__import__('core').__file__).parent

    def test_core_reads_state_only_through_the_reader_view(self):
        source = (self.RUNTIME / 'core.py').read_text()
        self.assertEqual(len(re.findall(r'self\.store\.read\(\)', source)), 1)
        self.assertIn('return revision, withdrawn_support.reader_view(state)', source)

    def test_entity_views_read_records_only_through_the_reader_view(self):
        source = (self.RUNTIME / 'entity_domain.py').read_text()
        self.assertEqual(re.findall(r'state\.get\("events"\)', source), [])


class SupportCost(unittest.TestCase):
    """The support walk is one cached evaluation over all records: its cost does not grow with how they chain."""

    def test_wide_deep_and_ring_shaped_citations_stay_cheap_and_exact(self):
        import time
        import withdrawn_support
        withdrawn_support._solve.cache_clear()
        width, depth = 16, 12
        events = {f'e0-{n}': {'source_id': f'e0-{n}', 'sources': ['input-gone']} for n in range(width)}
        for layer in range(1, depth + 1):
            for n in range(width):
                events[f'e{layer}-{n}'] = {'source_id': f'e{layer}-{n}',
                                           'sources': [f'e{layer - 1}-{m}' for m in range(width)]}
        ring = {f'r{n}': {'source_id': f'r{n}', 'sources': [f'r{(n + 1) % width}']} for n in range(width)}
        mixed = {'m': {'source_id': 'm', 'sources': [f'e{depth}-0', 'input-kept']}}
        state = {'events': {**events, **ring, **mixed}, 'withdrawn_inputs': {'input-gone': {}}, 'inputs': {'input-kept': {}}}
        started = time.perf_counter()
        readable, affected = withdrawn_support.split(state)
        self.assertLess(time.perf_counter() - started, 2.0)
        self.assertEqual(affected[f'e{depth}-0']['support']['status'], 'support_withdrawn')
        self.assertEqual(affected['m']['support']['status'], 'partly_withdrawn')
        self.assertTrue(all(f'r{n}' in readable for n in range(width)))


if __name__ == '__main__':
    unittest.main()
