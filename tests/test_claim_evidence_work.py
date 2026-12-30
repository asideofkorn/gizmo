"""One request checks each piece of claim evidence once, and answers exactly as separate checks would.

Fictional data only. Runs on the Git store here; test_postgres_runtime runs it on PostgreSQL."""
from collections import Counter
import json
import unittest
from unittest.mock import patch

from evolution import Evolution
import read_session
import test_withdrawn_support
from test_claim_updates import VALUE


class Fixture(test_withdrawn_support.Fixture):
    def cite(self, name, sources):
        return self.agent.capture_claim(self.op(), 'library', f'Atlas {name}', 'loan', VALUE, sources,
                                        self.rev())['result']['claim_id']

    def event(self, sources=None):
        """A saved observation to cite, pinned at the Core revision that has it."""
        made = self.record('observation', sources or [self.moved['source_id']], text='Fictional shelf note')
        return {'source_id': made, 'revision': self.head(), 'locator': 'line 1'}

    def request(self, engine=None):
        with read_session.scope():
            return (engine or self.e).query_domain('library', include_history=True, limit=100)

    def same_as_separate_checks(self, engine=None):
        """Outside a read request nothing is shared: every check reads for itself. Both must agree."""
        shared = self.request(engine)
        self.assertEqual(shared, (engine or self.e).query_domain('library', include_history=True, limit=100))
        with patch('evolution.EVIDENCE_BATCH', 2):
            self.assertEqual(shared, self.request(engine))
        return shared

    def availability(self, view, source):
        return {found['availability'] for rows in ('matches', 'provisional', 'gaps') for row in view[rows]
                for found in row.get('evidence', row.get('sources', [])) if found['source_id'] == source['source_id']}


class EvidenceWork(Fixture, unittest.TestCase):
    def test_each_binding_is_checked_once_per_request_and_per_write(self):
        self.loan()
        shared, event = self.save('Fictional shared note.'), self.event()
        for n in range(5):
            self.cite(n, [shared, event, self.save(f'Fictional note {n}.')])
        checked = Counter()
        original = Evolution._source
        def counting(engine, source, *args, **options):
            checked[json.dumps(source, sort_keys=True)] += 1
            return original(engine, source, *args, **options)
        for label, run in (('read', self.request), ('write', lambda: self.cite('last', [shared, event]))):
            with self.subTest(label), patch.object(Evolution, '_source', counting):
                checked.clear()
                run()
                self.assertGreaterEqual(len(checked), 7)
                self.assertEqual(set(checked.values()), {1})

    def test_shared_checks_answer_as_separate_checks_do(self):
        self.loan()
        kept, gone, edited = (self.save(f'Fictional note {n}.') for n in range(3))
        event, reached = self.event(), self.event([gone['source_id']])
        self.cite('kept', [kept, event])
        self.cite('also kept', [kept, dict(kept, locator='line 1-1'), {**kept, 'source_id': 'external:catalog'}])
        self.cite('gone', [kept, gone])
        self.cite('reached', [reached])
        self.cite('edited', [edited, kept])
        before = self.same_as_separate_checks()
        self.assertEqual(self.availability(before, gone), {'available'})
        def edit(state, _):
            row = state['inputs'][edited['source_id']]
            state.write_bytes(row['path'], state.read_bytes(row['path']) + b'\nMore fictional text.')
            return {}
        self.core.store.transact(self.op(), {'fixture': 'edit'}, self.head(), edit)
        self.withdraw(gone)
        # The next request sees the withdrawal: nothing is kept between requests.
        after = self.same_as_separate_checks()
        for source, expected in ((kept, 'available'), (event, 'available'), (gone, 'withdrawn'), (edited, 'changed')):
            self.assertEqual(self.availability(after, source), {expected})
        self.assertNotIn('available', self.availability(after, reached))

    def test_callers_get_independent_copies(self):
        self.loan()
        source = self.save('Fictional note.')
        with read_session.scope():
            first = self.e._sources([source])
            first[0].update(availability='withdrawn', title='Edited')
            self.assertEqual(self.e._sources([source])[0]['availability'], 'available')
            self.assertEqual(self.e._sources([source], include_content=True)[0]['content'], 'Fictional note.')
            self.assertNotIn('content', self.e._sources([source])[0])

    def test_a_workspace_larger_than_the_cache_budget_is_still_loaded_once(self):
        self.loan()
        for n in range(4):
            self.cite(n, [self.save(f'Fictional note {n}.')])
        store, loads = type(self.e.core_store), []
        original = store._load_uncached
        def counting(engine):
            if engine is self.e.core_store:
                loads.append(1)
            return original(engine)
        with patch.object(read_session, 'MAX_BYTES', 0), patch.object(store, '_load_uncached', counting):
            self.request()
        self.assertEqual(len(loads), 1)


if __name__ == '__main__':
    unittest.main()
