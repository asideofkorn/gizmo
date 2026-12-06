"""Read-only, request-local memoization with a concurrent-publication fence.

No cache survives a call. Keys include the resolved workspace and immutable
revisions. All participating refs (including HEAD) must remain unchanged across
the request; otherwise fail closed and let the caller retry. Mutations never
enter this scope. A cache is not an authority or a replacement for validation.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import copy
import functools
import json

import request_metrics

CURRENT = ContextVar('gizmo_read_session', default=None)
MAX_ENTRIES = 4096
MAX_BYTES = 32 * 1024 * 1024


class Session:
    def __init__(self):
        self.cache = {}
        self.guards = {}
        self.bytes = 0

    def guard(self, store):
        key = str(store.root)
        if key not in self.guards:
            self.guards[key] = (store, store._git('show-ref', '--head').stdout)

    def verify(self):
        from store import Conflict
        for store, before in self.guards.values():
            if store._git('show-ref', '--head').stdout != before:
                raise Conflict('Workspace refs changed during read; retry against a fresh snapshot.')


@contextmanager
def scope(enabled=True):
    if not enabled or CURRENT.get() is not None:
        yield
        return
    session = Session()
    token = CURRENT.set(session)
    try:
        yield
        with request_metrics.span('snapshot_fence'):
            session.verify()
    finally:
        CURRENT.reset(token)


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
    try:
        size = len(value) if isinstance(value, bytes) else len(json.dumps(value, ensure_ascii=False).encode())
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
