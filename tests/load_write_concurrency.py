"""On-demand load test: write conflict rate with workspace-wide versus per-record checks.

Not part of the suite (the file name is not test_*). Run it against an isolated test
database, never a live workspace:

    GIZMO_TEST_PG_DSN=... .venv/bin/python tests/load_write_concurrency.py [--writers 8] [--writes 10]

Each simulated agent reads the Core revision, then edits its own fictional task with it
(update_task, one of the operations checked per record; see PER_RECORD_OPERATIONS),
and on a conflict reads again and retries, as clients do. It runs twice on fresh workspaces:
"before" emulates the earlier rule (the named revision must be the current one, and a
publication racing the write is not re-validated); "after" is the current store.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
from uuid import uuid4

import gizmo_core

sys.path.insert(0, str(gizmo_core.RUNTIME))

from core import Core  # noqa: E402
import postgres_store  # noqa: E402
from postgres_store import PostgresStore  # noqa: E402
from store import Conflict  # noqa: E402


def earlier_rule():
    """Patch the store to refuse any stale revision and any race, as before per-record checks."""
    original = PostgresStore.transact
    def strict(self, operation_id, payload, expected_revision, apply, **kwargs):
        if expected_revision is not None and self.receipt(operation_id) is None and expected_revision != self.read()[0]:
            raise Conflict('Workspace revision changed.')
        return original(self, operation_id, payload, expected_revision, apply, **kwargs)
    attempts = postgres_store.WRITE_ATTEMPTS
    PostgresStore.transact = strict
    postgres_store.WRITE_ATTEMPTS = 1
    def restore():
        PostgresStore.transact = original
        postgres_store.WRITE_ATTEMPTS = attempts
    return restore


def run(writers, writes, dsn):
    with TemporaryDirectory() as temp:
        root = Path(temp) / 'workspace'
        PostgresStore.initialize(root, dsn, 'synthetic-load-' + uuid4().hex, dsn_env='GIZMO_TEST_PG_DSN')
        core = Core(root, writable=True)
        lines = ''.join(f'Fictional chore {n}: tidy shelf {n}.\n' for n in range(writers))
        saved = core.capture_input(operation_id='op-load-input', title='Fictional chores', input_type='observation',
                                   content=lines, author='Fixture author', captured='2026-12-01', coverage='full',
                                   tags=['fixture'], expected_revision=core.store.read()[0])
        source = (saved['result']['source_id'], saved['revision'])
        tasks = [core.capture_task(f'op-load-task-{n}', *source, f'Tidy shelf {n}', core.store.read()[0],
                                   locator=f'line {n + 1}')['result']['task_id'] for n in range(writers)]
        barrier = threading.Barrier(writers)
        def agent(n):
            mine, attempts, conflicts, failed = Core(root, writable=True), 0, 0, 0
            barrier.wait(timeout=60)
            for k in range(writes):
                for _ in range(50):
                    attempts += 1
                    try:
                        mine.update_task(f'op-load-{n}-{k}', tasks[n], 'load test', mine.store.read()[0],
                                         title=f'Tidy shelf {n}, pass {k}')
                        break
                    except Conflict:
                        conflicts += 1
                else:
                    failed += 1
            return attempts, conflicts, failed
        started = time.monotonic()
        with ThreadPoolExecutor(writers) as pool:
            results = list(pool.map(agent, range(writers)))
        elapsed = time.monotonic() - started
    attempts, conflicts, failed = (sum(column) for column in zip(*results))
    return {'writes': writers * writes, 'attempts': attempts, 'conflicts': conflicts, 'gave_up': failed,
            'conflict_rate': conflicts / attempts, 'seconds': round(elapsed, 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--writers', type=int, default=8)
    parser.add_argument('--writes', type=int, default=10)
    args = parser.parse_args()
    dsn = os.environ.get('GIZMO_TEST_PG_DSN')
    if not dsn:
        raise SystemExit('Set GIZMO_TEST_PG_DSN to an isolated test database.')
    restore = earlier_rule()
    try:
        before = run(args.writers, args.writes, dsn)
    finally:
        restore()
    after = run(args.writers, args.writes, dsn)
    for label, row in (('before', before), ('after', after)):
        print(f"{label:6} writes={row['writes']} attempts={row['attempts']} conflicts={row['conflicts']} "
              f"conflict_rate={row['conflict_rate']:.1%} gave_up={row['gave_up']} seconds={row['seconds']}")


if __name__ == '__main__':
    main()
