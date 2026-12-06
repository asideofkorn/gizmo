"""Content-free MCP attempt metrics. Inclusive spans overlap; never sum them.

The first observable boundary is SDK tools/call dispatch (not socket ingress).
Only a bounded in-memory queue is touched by requests; a daemon drains to a
workspace-local rotating file. Saturation, contention and shutdown may lose
metrics, never tool results. No data is written to protocol stdout.
"""
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import functools
import hashlib
import json
import os
from pathlib import Path
from queue import Queue, Full
import threading
import time
import uuid
import fcntl

CURRENT = ContextVar('gizmo_request_metrics', default=None)
SCHEMA = 1
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_AGE_SECONDS = 7 * 86400


def count(name, amount=1):
    current = CURRENT.get()
    if current is not None:
        current.counts[name] += amount


@contextmanager
def span(name):
    current = CURRENT.get()
    if current is None:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        current.spans[name] += (time.perf_counter() - started) * 1000


def measured(name, counter=None):
    def decorate(fn):
        @functools.wraps(fn)
        def run(*args, **kwargs):
            if counter:
                count(counter)
            with span(name):
                return fn(*args, **kwargs)
        return run
    return decorate


class Attempt:
    def __init__(self, tool):
        self.started = time.perf_counter()
        self.tool = tool
        self.request_id = uuid.uuid4().hex
        self.counts = Counter()
        self.spans = Counter()
        self.revisions = {}
        self.handler_started = None
        self.error = None


class Sink:
    def __init__(self, folder, base):
        self.folder = Path(folder)
        self.base = base
        self.queue = Queue(maxsize=256)
        self.dropped = 0
        self._lock = threading.Lock()
        self.thread = threading.Thread(target=self._drain, daemon=True, name='gizmo-metrics')
        self.thread.start()

    def submit(self, row):
        with self._lock:
            row = {**self.base, **row, 'dropped_before': self.dropped}
            try:
                self.queue.put_nowait(row)
            except Full:
                self.dropped += 1

    def _drain(self):
        while True:
            row = self.queue.get()
            try:
                self._write(row)
            except Exception:
                with self._lock:
                    self.dropped += 1
            finally:
                self.queue.task_done()

    def _write(self, row):
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = os.open(self.folder / 'metrics.lock', os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = self.folder / 'metrics.jsonl'
            old = self.folder / 'metrics.previous.jsonl'
            for file in (path, old):
                if file.exists() and time.time() - file.stat().st_mtime > MAX_AGE_SECONDS:
                    file.unlink()
            data = (json.dumps(row, separators=(',', ':'), allow_nan=False) + '\n').encode()
            if len(data) > 16384:
                raise ValueError('Metric exceeds fixed record budget')
            if path.exists() and path.stat().st_size + len(data) > MAX_FILE_BYTES:
                os.replace(path, old)
            fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
        finally:
            os.close(lock)


def install(server, root, version, profile):
    """Wrap actual SDK tools/call, including unknown tools and validation errors."""
    if os.environ.get('GIZMO_REQUEST_METRICS', 'on').lower() in {'off', '0', 'false'}:
        return server
    from mcp import types
    import calllog
    folder = calllog.folder_for(root)
    if folder is None:
        return server
    runtime = Path(__file__).parent
    build = hashlib.sha256(b''.join(p.name.encode() + p.read_bytes() for p in sorted(runtime.glob('*.py')))).hexdigest()
    sink = Sink(folder, {'metric_schema': SCHEMA, 'version': version, 'code_digest': build,
                         'workspace': hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:16],
                         'profile': profile, 'session': uuid.uuid4().hex[:16], 'index_revision': None, 'index_status': 'not_used'})
    server.request_metrics = sink
    original = server._mcp_server.request_handlers[types.CallToolRequest]
    schema_digest = None
    tool_names = set()

    async def measured_call(request):
        nonlocal schema_digest, tool_names
        attempt = Attempt(request.params.name if request.params.name in tool_names else 'unknown')
        token = CURRENT.set(attempt)
        outcome = 'error'
        sizes = {'structured_bytes': None, 'tool_result_bytes': None, 'wire_bytes': None}
        result_count = None
        truncated = None
        try:
            if schema_digest is None:
                with span('schema_metadata'):
                    definitions = await server.list_tools()
                    tool_names = {t.name for t in definitions}
                    schema_digest = hashlib.sha256(json.dumps([t.model_dump(mode='json') for t in definitions],
                                                               sort_keys=True).encode()).hexdigest()
            attempt.tool = request.params.name if request.params.name in tool_names else 'unknown'
            result = await original(request)
            outcome = ('timeout' if attempt.error == 'TimeoutError' else 'error') if result.root.isError else 'ok'
            structured = result.root.structuredContent
            if isinstance(structured, dict):
                result_count = sum(len(structured.get(k, [])) for k in ('matches', 'provisional'))
                truncated = bool(structured.get('truncated', False))
            # A separately measured size probe, not claimed as wire serialization.
            try:
                with span('size_probe'):
                    sizes['tool_result_bytes'] = len(result.root.model_dump_json(by_alias=True, exclude_none=True).encode())
                    if structured is not None:
                        sizes['structured_bytes'] = len(json.dumps(structured, ensure_ascii=False, separators=(',', ':')).encode())
            except Exception:
                count('metric_errors')
            return result
        except BaseException as exc:
            outcome = 'cancelled' if type(exc).__name__ in {'CancelledError', 'Cancelled'} else 'timeout' if isinstance(exc, TimeoutError) else 'error'
            raise
        finally:
            elapsed = (time.perf_counter() - attempt.started) * 1000
            CURRENT.reset(token)
            row = {'request_id': attempt.request_id, 'ts': datetime.now(timezone.utc).isoformat(), 'tool': attempt.tool,
                         'schema_digest': schema_digest, 'outcome': outcome, 'error_category': attempt.error,
                         'dispatch_to_ready_ms': elapsed, 'queue_ms': None, 'transport_ms': None,
                         'sdk_dispatch_and_result_ms': max(0, elapsed - attempt.spans.get('handler', 0) - attempt.spans.get('size_probe', 0)),
                         'dispatch_to_handler_ms': attempt.handler_started,
                         'inclusive_ms': dict(attempt.spans), 'counts': dict(attempt.counts),
                         'revisions': attempt.revisions, 'result_count': result_count,
                         'truncated': truncated, **sizes}
            try:
                sink.submit(row)
            except Exception:
                pass
    server._mcp_server.request_handlers[types.CallToolRequest] = measured_call
    return server
