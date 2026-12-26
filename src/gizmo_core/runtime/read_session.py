"""Read-only, request-local memoization and one consistent view per request.

Nothing kept here survives a call, and neither does a helper process (see helpers). Keys include the resolved workspace and immutable
revisions. One thing outlives a call elsewhere: a PostgreSQL store may keep the
loaded state and access sets of a database snapshot in the process
(snapshot_cache) and serve them to a later read request, only after that request's
own transaction shows the database is unchanged, or has read every row published since
(snapshot_changes); the values are then those of its own snapshot. File contents, checked evidence and answers are never kept.
A PostgreSQL store reads every query of the request through one
read-only repeatable-read transaction, so the request sees the database as it
was when its first query ran: a publication committed meanwhile neither blocks
nor fails the read, and the next request sees it. A git store has no such
snapshot, so HEAD and the Core, evolution and work refs must remain unchanged
across the request; otherwise fail closed and let the caller retry. Mutations
never enter this scope; one may only activate() a session around its checks of
pinned source evidence, and then fences the pinned revision at commit. A cache is not an authority or a replacement for
validation.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import copy
import functools
import json
import os
import threading

import request_metrics

CURRENT = ContextVar('gizmo_read_session', default=None)
HELPERS = ContextVar('gizmo_call_helpers', default=None)
MAX_ENTRIES = 4096
MAX_BYTES = 32 * 1024 * 1024
# Always kept, unsized: a request asks for these on nearly every check, and there are only a few of each (one per
# scope, role or tip). Skipping the loaded state for its size reloaded the workspace on every read, hundreds of
# times a request, while the request held the object anyway. Everything else is per file or per claim and bounded.
PINNED = frozenset({'state', 'authorization', 'restricted', 'path_bindings', 'postgres_permission_epoch', 'lineage', 'history',
                    'snapshot_identity'})


class Session:
    def __init__(self, reuse=False):
        self.reuse = reuse  # Only a read request may use what the process kept (snapshot_cache), never a write's checks.
        self.cache = {}
        self.held = {}
        self.guards = {}
        self.bytes = 0
        self.snapshots = {}

    def guard(self, store):
        if getattr(store, 'snapshot_reads', False):
            return  # Every query of this request already reads one database snapshot.
        key = str(store.root)
        if key not in self.guards:
            self.guards[key] = (store, self._token(store))

    def snapshot(self, key, open_snapshot):
        """The request's shared read-only snapshot connection for key, opened on first use."""
        if key not in self.snapshots:
            self.snapshots[key] = open_snapshot()
        return self.snapshots[key]

    def close(self):
        snapshots, self.snapshots = self.snapshots, {}
        for connection, _ in snapshots.values():
            try:
                connection.close()  # Discards the read-only transaction; nothing to commit.
            except Exception:
                pass

    @staticmethod
    def _token(store):
        return store.guard_token()

    def verify(self):
        from store import Conflict
        for store, before in self.guards.values():
            if self._token(store) != before:
                raise Conflict('Workspace refs changed during read; retry against a fresh snapshot.')


class Helpers:
    """The Git helper processes one tool call shares, at most one per workspace, and the roots it reads."""

    def __init__(self):
        self.processes, self.roots, self.lock, self.owner = {}, set(), threading.Lock(), os.getpid()

    def open(self, root, start):
        if os.getpid() != self.owner:
            return None  # A process forked during the call must not talk over its parent's pipes.
        with self.lock:
            if root not in self.processes:
                self.processes[root] = start()
            return self.processes[root]

    def close(self):
        if os.getpid() == self.owner:
            for process in self.processes.values():
                process.close()


@contextmanager
def helpers(enabled=True):
    """Let Git reads until the end of this block share one helper process per workspace, started on first use.

    Reads and writes both use it: it answers from live refs and holds no result, so unlike a session it
    can't serve a write something stale. It always ends with the block, so none is idle, survives a call or
    crosses a fork, and none keeps a deleted pack open for longer than the call that opened it. A nested
    block shares the outer one's; enabled=False turns helpers off inside the block."""
    if enabled and HELPERS.get() is not None:
        yield
        return
    opened = Helpers() if enabled else None
    token = HELPERS.set(opened)
    try:
        yield
    finally:
        HELPERS.reset(token)
        if opened is not None:
            opened.close()


@contextmanager
def scope(enabled=True):
    if not enabled or CURRENT.get() is not None:
        yield
        return
    with helpers():
        session = Session(reuse=True)
        token = CURRENT.set(session)
        try:
            yield
            with request_metrics.span('snapshot_fence'):
                session.verify()
        finally:
            CURRENT.reset(token)
            session.close()


@contextmanager
def activate(session):
    """Run reads of already pinned, immutable state inside session; the caller closes it.

    For a mutation's validation reads only. The mutation itself stays outside: it
    must fence the pinned revision when it commits, since a session opened here
    does not see, or fail on, a later publication.
    """
    token = CURRENT.set(session)
    try:
        yield
    finally:
        CURRENT.reset(token)


def _sizing(value):
    """Size-only JSON stand-ins so set and byte values count against the budget instead of skipping it."""
    if isinstance(value, (set, frozenset)):
        return list(value)
    if isinstance(value, (bytes, bytearray)):
        return value.decode('latin-1')
    raise TypeError(type(value).__name__)


def memo(category, key, load, *, clone=False):
    session = CURRENT.get()
    if session is None:
        return load()
    cache_key = (category, key)
    if cache_key in session.cache:
        request_metrics.count(category + '_cache_hits')
        value = session.cache[cache_key]
        return copy.deepcopy(value) if clone else value
    request_metrics.count(category + '_cache_misses')
    value = load()
    if category in PINNED:
        session.cache[cache_key] = copy.deepcopy(value) if clone else value
        return value
    try:
        size = len(value) if isinstance(value, bytes) else len(json.dumps(value, ensure_ascii=False, default=_sizing).encode())
    except (TypeError, ValueError):
        request_metrics.count('cache_budget_skips')
        return value
    size += len(json.dumps(cache_key, ensure_ascii=False).encode())
    if len(session.cache) < MAX_ENTRIES and session.bytes + size <= MAX_BYTES:
        session.cache[cache_key] = copy.deepcopy(value) if clone else value
        session.bytes += size
    else:
        request_metrics.count('cache_budget_skips')
    return value


def hold(category, key, load, *, session=None):
    """memo() without the size budget, for a value the request would otherwise rebuild for every claim.

    A large account exceeds the budget exactly when rebuilding costs most, so the budget must not decide here.
    The caller keeps the values few or small, and shares them read-only. A write names its own session, which
    is active only around its reads of pinned evidence."""
    session = session or CURRENT.get()
    if session is None:
        return load()
    if (category, key) in session.held:
        request_metrics.count(category + '_cache_hits')
    else:
        request_metrics.count(category + '_cache_misses')
        session.held[category, key] = load()
    return session.held[category, key]


def holds(category, key):
    session = CURRENT.get()
    return session is not None and (category, key) in session.held


def verified(category):
    """Memoize a read-only evidence/entity check; callers receive independent copies."""
    def decorate(fn):
        @functools.wraps(fn)
        def call(self, *args, **kwargs):
            if CURRENT.get() is None:
                return fn(self, *args, **kwargs)
            key = (str(self.store.root), json.dumps([args, kwargs], sort_keys=True, ensure_ascii=False))
            return memo(category, key, lambda: fn(self, *args, **kwargs), clone=True)
        return call
    return decorate
