"""What a withdrawal reaches: every derived record that cites a withdrawn source is listed as affected, computed
at read. Fictional data only. The tables run on the Git store; test_postgres_runtime runs them on PostgreSQL."""
import json
import unittest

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
