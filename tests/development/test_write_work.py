"""What a PostgreSQL save compares and asks about: the copy a write is compared with, and the access lookup that reads
only the sources a write touches. Generated fictional payloads; no database."""
import copy
import enum
import os
import random
import unittest
from unittest.mock import patch

import postgres_store
from postgres_store import PostgresStore
import read_session

IDS = [f'in-{n}' for n in range(30)]


def value(rng, depth):
    """Any value a jsonb payload can load as."""
    if depth == 0 or rng.random() < .4:
        return rng.choice([None, True, False, 0, 1, -7, 10 ** 40, 0.0, -0.0, 1.0, 5e-324, 1.7976931348623157e308, 0.1,
                           '', 'plain', 'naïve 雪 🙂', 'quote " and \\', '\u2028'])
    if rng.random() < .5:
        return [value(rng, depth - 1) for _ in range(rng.randrange(4))]
    return {rng.choice(['b', 'a', 'é', '', '1']): value(rng, depth - 1) for _ in range(rng.randrange(4))}


def shape(item):
    """Equality that also tells 1 from True and 1.0, 0.0 from -0.0, and one key order from another."""
    if isinstance(item, dict):
        return [(shape(key), shape(entry)) for key, entry in item.items()]
    return [shape(entry) for entry in item] if isinstance(item, list) else (type(item), repr(item))


class IndependentCopyTests(unittest.TestCase):
    def test_a_copy_is_exact_and_shares_nothing(self):
        rng = random.Random(20261224)
        for _ in range(2000):
            rows = {('events', f'ev-{n}'): {'nested': value(rng, 5)} for n in range(3)}
            before = copy.deepcopy(rows)
            made = postgres_store._independent(rows)
            self.assertEqual([(key, shape(row)) for key, row in made.items()], [(key, shape(row)) for key, row in rows.items()])
            for row in rows.values():
                nested = row['nested']
                if isinstance(nested, list):
                    nested.append('changed')
                    for entry in nested:
                        if isinstance(entry, dict):
                            entry['changed'] = True
                row['added'] = 1
            self.assertEqual(made, before)

    def test_what_marshal_refuses_is_still_copied(self):
        class Kind(str, enum.Enum):
            NOTE = 'note'

        class Text(str):
            pass

        class Row(dict):
            pass
        deep = []
        for _ in range(300):
            deep = [deep]
        for item in (Kind.NOTE, Text('x'), Row(a=[1])):
            rows = {('events', 'ev'): {'item': item, 'deep': deep}}
            with self.assertRaises(ValueError):
                postgres_store.marshal.dumps(rows)
            made = postgres_store._independent(rows)
            self.assertEqual(made, rows)
            self.assertIs(type(made[('events', 'ev')]['item']), type(item))
            self.assertIsNot(made[('events', 'ev')], rows[('events', 'ev')])


class Sources:
    """A connection holding only a source table."""

    def __init__(self, rows):
        self.rows, self.whole, self.asked = rows, 0, []

    def execute(self, query, params):
        assert 'FROM gizmo_pg_sources' in query, query
        if 'ANY' in query:
            self.asked.append(params[1])
            found = [row for row in self.rows if row[0] in params[1]]
        else:
            self.whole += 1
            found = self.rows

        class Result:
            def fetchall(self):
                return found
        return Result()


def store(role='reader'):
    made = PostgresStore.__new__(PostgresStore)
    made.root, made.workspace, made.role = 'root', 'synthetic', role
    return made


class AccessLookupTests(unittest.TestCase):
    def test_it_agrees_with_the_whole_denied_set_on_every_id_asked(self):
        rng, denied_seen, allowed_seen = random.Random(20261225), 0, 0
        for _ in range(3000):
            rows = [(key, rng.random() < .08, ['operator'] + ['reader'] * (rng.random() < .92),
                     {'sources': rng.sample(IDS, rng.choice([0, 0, 1, 2])), 'claim_id': rng.choice(IDS)})
                    for key in rng.sample(IDS, 22)]
            whole = store()._denied(Sources(rows))
            asked = set(rng.sample(IDS, rng.randrange(1, 4)))  # some name no source at all
            found = store()._denied_among(Sources(rows), asked)
            self.assertEqual(found & asked, whole & asked)
            denied_seen += bool(whole & asked)
            allowed_seen += bool(asked - whole)
        self.assertGreater(min(denied_seen, allowed_seen), 500)

    def test_it_reads_only_what_the_ids_cite(self):
        rows = [(f'in-{n}', n == 3, ['reader'], {'sources': [f'in-{n + 1}'] if n < 3 else []}) for n in range(30)]
        conn = Sources(rows)
        self.assertIn('in-0', store()._denied_among(conn, ['in-0']))
        self.assertEqual((conn.asked, conn.whole), ([['in-0'], ['in-1'], ['in-2'], ['in-3']], 0))
        conn = Sources(rows)
        self.assertEqual(store()._denied_among(conn, []), frozenset())
        self.assertEqual((conn.asked, conn.whole), ([], 0))

    def test_long_chains_and_many_ids_read_the_table_once(self):
        chain = [(f'c-{n}', n == 40, ['reader'], {'sources': [f'c-{n + 1}']}) for n in range(41)]
        conn = Sources(chain)
        self.assertIn('c-0', store()._denied_among(conn, ['c-0']))
        self.assertEqual((len(conn.asked), conn.whole), (postgres_store.LOOKUP_ROUNDS, 1))
        conn = Sources(chain)
        self.assertIn('c-0', store()._denied_among(conn, ['c-0', *(f'x-{n}' for n in range(postgres_store.LOOKUP_IDS))]))
        self.assertEqual((conn.asked, conn.whole), ([], 1))

    def test_nothing_is_remembered_between_writes(self):
        rows = [('in-0', False, ['reader'], {})]
        conn, reader = Sources(rows), store()
        self.assertEqual(reader._denied_among(conn, ['in-0']), frozenset())
        rows[0] = ('in-0', True, ['reader'], {})
        self.assertEqual(reader._denied_among(conn, ['in-0']), {'in-0'})

    def test_a_read_request_uses_its_own_denied_set(self):
        conn, reader = Sources([('in-0', True, ['reader'], {}), ('in-1', False, ['reader'], {})]), store()
        # This store has no database whose snapshot the cache between reads could ask about, so that cache is off.
        with patch.dict(os.environ, GIZMO_SNAPSHOT_CACHE_MB='0'), \
                patch.object(read_session.Session, 'verify', lambda self: None), read_session.scope():
            for _ in range(3):
                self.assertEqual(reader._denied_among(conn, ['in-0', 'in-1']), {'in-0'})
        self.assertEqual((conn.asked, conn.whole), ([], 1))


if __name__ == '__main__':
    unittest.main()
