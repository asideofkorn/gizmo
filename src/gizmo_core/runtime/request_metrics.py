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
import re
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
PROBLEM_SCHEMA = 1
MAX_PROBLEM_FILE_BYTES = 5 * 1024 * 1024
MAX_PROBLEM_MESSAGE = 500
MAX_PROBLEM_FRAMES = 4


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
        self.frames = None


def frames_of(exc):
    """The innermost Core frames of a failure, as file:line function, with no locals or values."""
    import traceback
    runtime = Path(__file__).resolve().parent
    own = []
    for frame in traceback.extract_tb(exc.__traceback__):
        try:
            path = Path(frame.filename).resolve()
        except (OSError, ValueError):
            continue
        if path.parent == runtime:
            own.append(f"{path.name}:{frame.lineno} {frame.name}")
    return own[-MAX_PROBLEM_FRAMES:]


_ECHOED_INPUT = re.compile(r"input_value=.*?(?=, input_type=|\]|$)")
_DOCS_LINK = re.compile(r"For further information visit \S+")


def problem_row(attempt, outcome, message):
    """A failed call, kept for triage: the scrubbed error message and where it happened, never the arguments."""
    import calllog
    text = " ".join(str(message or "").split())
    text = calllog.scrub_text(_DOCS_LINK.sub("", _ECHOED_INPUT.sub("input_value=[omitted]", text))).strip()
    if len(text) > MAX_PROBLEM_MESSAGE:
        text = text[:MAX_PROBLEM_MESSAGE - 1] + "…"
    return {'problem_schema': PROBLEM_SCHEMA, 'request_id': attempt.request_id,
            'ts': datetime.now(timezone.utc).isoformat(), 'tool': attempt.tool, 'outcome': outcome,
            'error_category': attempt.error or 'invalid_request', 'message': text, 'frames': attempt.frames or []}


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

    def record_problem(self, row):
        try:
            self._write_problem({**self.base, **row})
        except Exception:
            with self._lock:
                self.dropped += 1

    def _write_problem(self, row):
        """Append to problems-YYYY-MM.jsonl, kept three months; a full month drops further rows."""
        import calllog
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = os.open(self.folder / 'problems.lock', os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            calllog.prune(self.folder, prefix='problems-')
            path = self.folder / f"problems-{row['ts'][:7]}.jsonl"
            data = (json.dumps(row, separators=(',', ':'), allow_nan=False) + '\n').encode()
            if path.exists() and path.stat().st_size + len(data) > MAX_PROBLEM_FILE_BYTES:
                raise ValueError('Problem log is full for this month')
            fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
        finally:
            os.close(lock)


def _error_text(result):
    for item in getattr(result.root, 'content', None) or []:
        if getattr(item, 'type', None) == 'text':
            return item.text
    return None


def install(server, root, version, profile, identify=None):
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
    from core_version import BUILD
    sink = Sink(folder, {'metric_schema': SCHEMA, 'version': version, 'core_build': BUILD['label'], 'code_digest': build,
                         'workspace': hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:16],
                         'profile': profile, 'session': uuid.uuid4().hex[:16], 'index_revision': None, 'index_status': 'not_used'})
    server.request_metrics = sink
    original = server._mcp_server.request_handlers[types.CallToolRequest]
    schema_digest = None
    tool_names = set()
    client = {}  # one connection per process: app/session/saved_by, looked up once

    def who():
        if not client and identify is not None:
            try:
                client.update(identify() or {})
            except Exception:
                pass
        # 'session' already names this metrics connection; the client's own session goes in client_session.
        return {'app': client.get('app'), 'client_session': client.get('session'), 'saved_by': client.get('saved_by')}

    async def measured_call(request):
        nonlocal schema_digest, tool_names
        attempt = Attempt(request.params.name if request.params.name in tool_names else 'unknown')
        token = CURRENT.set(attempt)
        outcome = 'error'
        sizes = {'structured_bytes': None, 'tool_result_bytes': None, 'wire_bytes': None}
        result_count = None
        truncated = None
        message = None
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
            if result.root.isError:
                message = _error_text(result)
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
            message = f"{type(exc).__name__}: {exc}"
            if attempt.frames is None:
                attempt.frames = frames_of(exc)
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
                         'truncated': truncated, **sizes, **who()}
            try:
                sink.submit(row)
                if outcome in {'error', 'timeout'}:
                    # Written before the call returns: failures are rare, and a server that exits
                    # right after one must not lose it the way queued metrics can be lost.
                    sink.record_problem({**problem_row(attempt, outcome, message), **who()})
            except Exception:
                pass
    server._mcp_server.request_handlers[types.CallToolRequest] = measured_call
    return server
