"""The PostgreSQL reader's filter: the walk over a payload's citations is linear, and what it lets through is exactly
what the plain definitions below let through. Generated fictional payloads; no database."""
import ast
import copy
from pathlib import Path
import random
import unittest

import postgres_store
from postgres_store import COLLECTIONS, PostgresStore
import withdrawn_support

IDS = [f'id-{n}' for n in range(40)]
FIELDS = ['source_id', 'input_id', 'sources', 'source_ids', 'approval_sources', 'work_id', 'candidate_id', 'claim_id',
          'repair_id', 'claim_ids', 'pair', 'source_bindings', 'versions', 'text']


# The definitions the store shipped with, one level at a time: slow, plain, and the reference for every test here.
def plain_refs(value):
    found = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ('source_id', 'input_id') and isinstance(item, str):
                found.add(item)
            elif key in ('sources', 'source_ids', 'approval_sources') and isinstance(item, list):
                found.update(v for v in item if isinstance(v, str))
            found.update(plain_refs(item))
    elif isinstance(value, list):
        for item in value:
            found.update(plain_refs(item))
    return found


def plain_dependencies(value):
    found = plain_refs(value)
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ('work_id', 'candidate_id', 'claim_id', 'repair_id') and isinstance(item, str):
                found.add(item)
            if key in ('claim_ids', 'pair') and isinstance(item, list):
                found.update(v for v in item if isinstance(v, str))
            found.update(plain_dependencies(item))
    elif isinstance(value, list):
        for item in value:
            found.update(plain_dependencies(item))
    return found


def plain_filter(state, denied):
    denied = set(denied)
    if not denied:
        return state
    rows = [(key, plain_dependencies(row)) for collection in COLLECTIONS if not collection.startswith('withdrawn_')
            and isinstance(state.get(collection), dict) for key, row in state[collection].items()]
    while True:
        following = denied | {key for key, found in rows if found & denied}
        if following == denied:
            break
        denied = following
    result = copy.deepcopy(state)
    for collection, value in list(result.items()):
        if collection.startswith('withdrawn_'):
            continue
        if collection in COLLECTIONS and isinstance(value, dict):
            result[collection] = {key: row for key, row in value.items()
                                  if key not in denied and not plain_dependencies(row) & denied}
        elif isinstance(value, list):
            result[collection] = [row for row in value if not plain_dependencies(row) & denied]
        elif plain_dependencies(value) & denied:
            del result[collection]
    return result


def plain_withheld(raw, filtered, restricted):
    if all(len(raw.get(c) or {}) == len(filtered.get(c) or {}) for c in withdrawn_support.DERIVED):
        return {}
    deps = {}  # two collections can hold one ID: it rests on what each of them cites
    for collection in COLLECTIONS:
        if not collection.startswith('withdrawn_') and isinstance(raw.get(collection), dict):
            for key, row in raw[collection].items():
                deps.setdefault(key, set()).update(plain_dependencies(row))
    blocked = set(restricted)
    while True:
        following = blocked | {key for key, found in deps.items() if found & blocked}
        if following == blocked:
            break
        blocked = following
    held = {}
    for collection in withdrawn_support.DERIVED:
        for key, row in (raw.get(collection) or {}).items():
            if key not in (filtered.get(collection) or {}) and key not in blocked:
                withdrawn_support.hold(held, collection, key, row)
    return held


def payload(rng, depth):
    """Any JSON value: citation fields holding strings, lists of strings, nested lists, objects and other scalars."""
    kind = rng.random()
    if depth == 0 or kind < .3:
        return rng.choice([rng.choice(IDS), rng.choice(IDS), '', None, 7, True, 1.5])
    if kind < .6:
        return [payload(rng, depth - 1) for _ in range(rng.randrange(4))]
    return {rng.choice(FIELDS): payload(rng, depth - 1) for _ in range(rng.randrange(5))}


def record(rng, key):
    row = {'source_id': key} if rng.random() < .7 else {}
    for _ in range(rng.randrange(3)):
        row[rng.choice(FIELDS)] = payload(rng, 3)
    return row


def workspace(rng):
    """A state as _inflate builds it: keyed collections (some sharing IDs), withdrawal tombstones and plain fields."""
    state = {collection: {key: record(rng, key) for key in rng.sample(IDS, rng.randrange(5))}
             for collection in rng.sample(sorted(COLLECTIONS), 9)}
    for collection in withdrawn_support.DERIVED:
        state[collection] = {key: record(rng, key) for key in rng.sample(IDS, rng.randrange(6))}
    state.update(format=1, listed=[payload(rng, 3) for _ in range(4)], single={'value': {'source_ids': rng.sample(IDS, 6)}},
                 withdrawn_other={'source_id': rng.choice(IDS)})
    return state


class CitationWalkTests(unittest.TestCase):
    def test_the_walk_finds_exactly_what_the_plain_definition_finds(self):
        rng, seen = random.Random(20261224), 0
        for n in range(10000):
            value = payload(rng, 6)
            expected = plain_refs(value), plain_dependencies(value)
            self.assertEqual((withdrawn_support.refs(value), withdrawn_support.dependencies(value)), expected, value)
            seen += expected[0] != expected[1]
        self.assertGreater(seen, 1000)  # the payloads do tell the two walks apart

    def test_named_shapes(self):
        for value, refs, typed in (
                ({'sources': ['a', ['b'], {'source_id': 'c'}, 3]}, {'a', 'c'}, set()),
                ({'sources': 'a', 'source_id': ['b'], 'input_id': {'input_id': 'c'}}, {'c'}, set()),
                ({'claim_id': 'a', 'pair': ['b', {'work_id': 'c'}], 'claim_ids': 'd'}, set(), {'a', 'b', 'c'}),
                ([[{'versions': [{'repair_id': 'a', 'source_ids': ['b']}]}]], {'b'}, {'a'}),
                ('a', set(), set()), (None, set(), set()), (['a'], set(), set())):
            with self.subTest(value):
                self.assertEqual(withdrawn_support.refs(value), refs)
                self.assertEqual(withdrawn_support.dependencies(value), refs | typed)

    def test_each_nested_value_is_read_once(self):
        reads = []

        class Counted(dict):
            def items(self):
                reads.append(1)
                return super().items()
        value = Counted(source_id='id-0')
        for _ in range(60):
            value = Counted(versions=[value], claim_id='id-1')
        for walk in (withdrawn_support.refs, withdrawn_support.dependencies):
            reads.clear()
            walk(value)
            self.assertEqual(len(reads), 61)


class ReaderFilterTests(unittest.TestCase):
    def test_only_visible_filters_and_it_builds_the_state_itself(self):
        """The filtered state shares its records with the one it came from, so nothing else may hold that one."""
        users = set()
        for path in Path(postgres_store.__file__).parent.glob('*.py'):
            for scope in ast.walk(ast.parse(path.read_text())):
                if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    users |= {(path.name, scope.name) for node in ast.walk(scope)
                              if getattr(node, 'attr', getattr(node, 'value', None)) == '_filter'}
        self.assertEqual(users, {('postgres_store.py', '_visible')})
        rows = [('__fields__', 'events', {'collection': True}), ('events', 'kept', {'source_id': 'kept', 'sources': ['b']}),
                ('events', 'gone', {'source_id': 'gone', 'sources': ['a']})]
        store = PostgresStore.__new__(PostgresStore)
        store._denied = lambda conn, sources: frozenset({'a'})
        store._restricted = lambda conn, sources: frozenset()
        first, stubs = store._visible(None, rows, stubs=True)
        second, none = store._visible(None, rows)
        self.assertEqual((list(first['events']), list(stubs), none), (['kept'], ['gone'], {}))
        self.assertIsNot(first['events'], second['events'])

    def test_generated_workspaces_filter_exactly_as_defined_and_the_raw_state_is_left_alone(self):
        rng, dropped, listed = random.Random(20261225), 0, 0
        for n in range(2000):
            raw = workspace(rng)
            restricted = set(rng.sample(IDS, rng.randrange(3)))
            denied = frozenset(restricted | set(rng.sample(IDS, rng.randrange(3))))
            before = copy.deepcopy(raw)
            visible = plain_filter(before, denied)
            withheld = plain_withheld(before, visible, restricted)
            edges = postgres_store._edges(raw)
            for shared in (None, edges):  # walked by each function itself, and shared as a load does
                found = PostgresStore._filter(None, raw, denied, shared)
                self.assertEqual(found, visible)
                self.assertEqual({c: list(v) for c, v in found.items() if isinstance(v, dict)},
                                 {c: list(v) for c, v in visible.items() if isinstance(v, dict)})  # same order
                self.assertEqual(PostgresStore._withheld(raw, found, restricted, shared), withheld)
                self.assertEqual(raw, before)  # _withheld compares against it, dropped collections included
            dropped += len(visible) < len(before)
            listed += bool(withheld)
        self.assertGreater(min(dropped, listed), 200, (dropped, listed))


if __name__ == '__main__':
    unittest.main()
