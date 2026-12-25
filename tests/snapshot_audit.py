"""Run PostgreSQL test modules while auditing what the process keeps between read requests (snapshot_cache).

    python tests/snapshot_audit.py --path src/gizmo_core/runtime --path tests MODULE [MODULE ...]

Test-only; nothing in the product imports it. It changes three things for the whole run:

- Every read tool a test calls directly on Core, Evolution or Coordinator runs as a read request, as the gateway runs it.
  One that the product calls itself, inside a write, stays as it is.
- Every value served from what was kept is compared with a cold load in the same database transaction.
- After every read request, everything kept is fingerprinted and compared with how it was first kept.

Any difference is recorded and fails the run, whatever the test itself does. The one test that edits kept rows on
purpose must be caught, both ways. A run that compared next to nothing fails too.
"""
import argparse
import collections
import functools
import hashlib
import json
from pathlib import Path
import sys
import threading
import unittest

FOUND = {}  # test -> what went wrong during it, each once.
ON_PURPOSE = 'test_snapshot_cache.SharingTests.test_the_fingerprint_catches_an_edit_in_place'
COUNTS = collections.Counter()
_seen = {}  # id(kept value) -> (the value, {part: digest}); holding the value keeps its id from being used again.
_busy = threading.local()
_lock = threading.Lock()
_test = ['no test']


def _plain(value):
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(type(value).__name__)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=_plain).encode()).hexdigest()


def _report(kind, slot, detail):
    COUNTS[kind] += 1
    with _lock:
        FOUND.setdefault(_test[0], {})[f'{kind}: {slot} {detail}'] = kind


def _parts(slot, value):
    """Everything a later request can reach from a kept value, by name. What isn't worked out yet is left out."""
    if slot[0] != 'state':
        return {'value': value}
    revision, again, state, receipts = value
    parts = {'revision': [revision, again, state.seq], 'state': state, 'withheld': state.withheld_records, 'receipts': receipts,
             'own': [state._changes, state.receipt_edits, state._partial_files, state._partial_prefixes]}
    view = state.__dict__.get('_reader_view', (None, None))[1]
    if view is not None:
        parts.update(view=view, view_withheld=view.withheld_records,
                     view_own=[view._changes, view.receipt_edits, view._partial_files, view._partial_prefixes])
        solved = view.__dict__.get('_withdrawn_support', (None, None))[1]
        if solved is not None:
            parts['support'] = solved
    return parts


def check_kept(cache):
    """Compare everything kept with how each part of it was when first seen."""
    with cache._lock:
        kept = [(slot, value) for slot, (value, _) in cache._kept.items()]
    with _lock:
        live = {id(value) for _, value in kept}
        for key in [key for key in _seen if key not in live]:
            del _seen[key]
    for slot, value in kept:
        with _lock:
            first = _seen.setdefault(id(value), (value, {}))[1]
        for part, content in _parts(slot, value).items():
            digest = _digest(content)
            COUNTS['fingerprints'] += 1
            if first.setdefault(part, digest) != digest:
                _report('changed in place', slot, part)


def install():
    import core
    import evolution
    import gateway
    import postgres_store
    import read_session
    import request_metrics
    import snapshot_cache
    import withdrawn_support
    import work

    def served(state):
        """What readers are shown of a Core state."""
        view = withdrawn_support.reader_view(state)
        return [view, view.withheld_records, withdrawn_support.affected(state)]

    original = postgres_store.PostgresStore._reused

    @functools.wraps(original)
    def reused(self, kind, load, size, scope=None):
        ran = []

        def tracked():
            ran.append(True)
            return load()
        value = original(self, kind, tracked, size, scope=scope)
        if ran or getattr(_busy, 'cold', False):
            return value
        token = request_metrics.CURRENT.set(None)  # A test that counts loads must not see this one.
        _busy.cold = True
        try:
            cold = load()
            slot = (kind, scope, self.role)
            if kind == 'state':
                pairs = {'revision': (value[:2], cold[:2]), 'seq': (value[2].seq, cold[2].seq), 'rows': (value[2], cold[2]),
                         'withheld': (value[2].withheld_records, cold[2].withheld_records), 'receipts': (value[3], cold[3])}
                if scope == 'core':
                    pairs['readers'] = (served(value[2]), served(cold[2]))
            else:
                pairs = {'value': (value, cold)}
            for part, (was, now) in pairs.items():
                COUNTS['comparisons with a cold load'] += 1
                if _digest(was) != _digest(now):
                    _report('differs from a cold load', slot, part)
        finally:
            _busy.cold = False
            request_metrics.CURRENT.reset(token)
        return value
    postgres_store.PostgresStore._reused = reused

    drop = snapshot_cache.SnapshotCache._drop

    @functools.wraps(drop)
    def dropping(self):
        with _lock:  # What the cache lets go of must not stay alive here: tests check that it is gone.
            for value, _ in self._kept.values():
                _seen.pop(id(value), None)
        drop(self)
    snapshot_cache.SnapshotCache._drop = dropping

    close = read_session.Session.close

    @functools.wraps(close)
    def closing(self):
        close(self)
        if self.reuse:
            COUNTS['read requests'] += 1
            check_kept(snapshot_cache.CACHE)
    read_session.Session.close = closing

    runtime = Path(snapshot_cache.__file__).parent

    def as_request(method):
        @functools.wraps(method)
        def call(*args, **kwargs):
            if runtime in Path(sys._getframe(1).f_code.co_filename).parents:
                return method(*args, **kwargs)
            with read_session.scope():
                return method(*args, **kwargs)
        return call
    for engine, names in ((core.Core, gateway.READS), (evolution.Evolution, {*evolution.READ_TOOLS, *gateway.EVOLUTION_WORK_READS}),
                          (work.Coordinator, gateway.WORK_READS)):
        for name in names:
            if name in vars(engine):
                setattr(engine, name, as_request(vars(engine)[name]))
                COUNTS['read tools wrapped'] += 1


class Result(unittest.TextTestResult):
    def startTest(self, test):
        _test[0] = test.id()
        super().startTest(test)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--path', action='append', default=[], help='prepended to sys.path, in order')
    parser.add_argument('--min-comparisons', type=int, default=1000)
    parser.add_argument('modules', nargs='+')
    args = parser.parse_args()
    sys.path[:0] = args.path
    install()
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(name) for name in args.modules)
    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    planted = FOUND.pop(ON_PURPOSE, {})
    problems = [f'{found} during {test}' for test, all_found in FOUND.items() for found in all_found]
    if 'test_snapshot_cache' in args.modules and set(planted.values()) != {'changed in place', 'differs from a cold load'}:
        problems.append(f'the edits made on purpose were not all caught: {sorted(planted)}')
    if result.skipped:
        problems.append(f'{len(result.skipped)} test(s) skipped')
    if COUNTS['comparisons with a cold load'] < args.min_comparisons:
        problems.append(f'only {COUNTS["comparisons with a cold load"]} comparisons; expected at least {args.min_comparisons}')
    print('SNAPSHOT-AUDIT:', dict(COUNTS), f'({len(planted)} kinds planted on purpose)', file=sys.stderr)
    for problem in problems:
        print('SNAPSHOT-AUDIT:', problem, file=sys.stderr)
    raise SystemExit(0 if result.wasSuccessful() and not problems else 1)


if __name__ == '__main__':
    main()
