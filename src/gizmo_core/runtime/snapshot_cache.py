"""The loaded PostgreSQL state a process keeps between read requests, while nothing changed.

What survives a read call, and all that does: for one database snapshot of one workspace, the loaded state of each
(scope, role) that was read, with its receipts, reader view and record support, and each role's denied and restricted
source IDs and path bindings. Never file contents, checked evidence, answers, errors, or anything a write loaded.

It is not an authority. Every request first reads the snapshot's identity in its own read-only repeatable-read
transaction (PostgresStore._snapshot_identity) and gets kept values only when the identity is equal, so all of them
belong to the database snapshot the request reads. The first request to see another identity either brings everything
kept up to its own snapshot, when only plain additions and changes were published since (snapshot_changes), or drops
all of it, whatever its scope or role: nothing kept ever mixes two snapshots. What was loaded RELOAD_SECONDS ago is
dropped rather than brought up again. A database that can't be reached fails the read as before.

Callers share what they get and must not change it. Each request gets its own snapshot shell around it
(PostgresStore._load), and tests/test_snapshot_cache.py fingerprints what is kept around every read tool.

Purged text must not wait in an idle process. A daemon thread, which runs only while something is kept, asks the
database every RECHECK_SECONDS without a read whether anything but plain additions and changes was published
(PostgresStore._still_published), and drops everything if so, if the
question fails, or if it has no answer after ANSWER_SECONDS. It also drops everything IDLE_SECONDS after the last read
that asked for it. Forking servers call suspend() in the parent, which must stay single-threaded and keeps nothing; a
forked child starts empty.
"""
import gc
import os
import threading
import time

IDLE_SECONDS = 120
RECHECK_SECONDS = 5
ANSWER_SECONDS = 5
RELOAD_SECONDS = 600
DEFAULT_MB = 128
# Python objects take about four times their marshalled size (measured on fictional workspaces of 10 and 110 MB).
OBJECT_FACTOR = 4


def limit_bytes():
    """The most this process may keep, from GIZMO_SNAPSHOT_CACHE_MB. 0, off or anything unreadable keeps nothing."""
    try:
        return max(0, int(float(os.environ.get('GIZMO_SNAPSHOT_CACHE_MB', DEFAULT_MB)) * 1024 * 1024))
    except (ValueError, OverflowError):
        return 0


def advances():
    """Whether what is kept may be brought up to a later snapshot. GIZMO_SNAPSHOT_ADVANCE=0 always loads again."""
    return os.environ.get('GIZMO_SNAPSHOT_ADVANCE', '1').strip().lower() not in ('0', 'off', 'false', 'no')


class SnapshotCache:
    def __init__(self, idle_seconds=IDLE_SECONDS, recheck_seconds=RECHECK_SECONDS, answer_seconds=ANSWER_SECONDS):
        self.idle_seconds = idle_seconds
        self.recheck_seconds = recheck_seconds
        self.answer_seconds = answer_seconds
        self.suspended = False
        self._reset()

    def _reset(self):
        """Empty, with a new lock and no thread: also the state of a forked child, which inherits neither safely."""
        self._lock = threading.Lock()
        self._thread = None
        self._identity = None
        self._kept = {}
        self._bytes = 0
        self._still = None
        self._used = 0.0
        self._loaded = 0.0  # when the oldest value kept was read in full
        self._cleared = 0
        self._scanned = None

    def _drop(self):
        self._identity, self._kept, self._bytes, self._still = None, {}, 0, None

    def scanned(self, moment):
        """What scan(moment, found) was last told, if that was at this very moment of the database; else None."""
        last = self._scanned
        return last[1] if last is not None and last[0] == moment else None

    def scan(self, moment, found):
        self._scanned = (moment, found)

    def enabled(self):
        return not self.suspended and limit_bytes() > 0

    def generation(self):
        """Read before the snapshot opens and passed to put: a request that began before a clear() keeps nothing after it."""
        with self._lock:
            return self._cleared

    def get(self, identity, slot):
        """(value,) kept in slot for exactly this identity, or None. Another identity drops everything kept."""
        with self._lock:
            if self._identity != identity:
                self._drop()
                return None
            self._used = time.monotonic()
            found = self._kept.get(slot)
            return found[:1] if found else None

    def held(self, identity, generation):
        """(their identity, {slot: (value, size)}) kept from another snapshot and still fit to be brought up to
        identity, or None. The values are shared: make new ones, change none."""
        with self._lock:
            if (not self._kept or self._identity == identity or generation != self._cleared
                    or time.monotonic() - self._loaded >= RELOAD_SECONDS):
                return None
            return self._identity, dict(self._kept)

    def advance(self, old, identity, kept, generation, still=lambda: True):
        """Replace everything kept for old with kept, {slot: (value, size)} for identity, unless something else
        happened to the cache meanwhile or it no longer fits."""
        with self._lock:
            size = sum(size for _, size in kept.values())
            if self.suspended or generation != self._cleared or self._identity != old or size > limit_bytes() \
                    or kept.keys() != self._kept.keys():
                return False
            self._identity, self._kept, self._bytes, self._still = identity, kept, size, still
            self._used = time.monotonic()
            return True

    def put(self, identity, slot, value, size, generation, still=lambda: True):
        """Keep value unless it doesn't fit, the cache was cleared since generation, or no thread can expire it.
        still() says whether what was read under identity is still the current publication, asked while idle."""
        with self._lock:
            if self.suspended or generation != self._cleared:
                return False
            if self._identity != identity:
                self._drop()
            held = self._bytes - (self._kept[slot][1] if slot in self._kept else 0)
            if held + size > limit_bytes():
                return False
            if self._thread is None:
                thread = threading.Thread(target=self._expire, daemon=True, name='gizmo-snapshot-cache')
                try:
                    thread.start()  # Waits for the lock held here before it looks.
                except RuntimeError:
                    return False
                self._thread = thread
            if not self._kept:
                self._loaded = time.monotonic()
            self._identity, self._still = identity, still
            self._kept[slot] = (value, size)
            self._bytes = held + size
            self._used = time.monotonic()
            return True

    def clear(self):
        """Drop everything now, and refuse what requests already running would still keep."""
        with self._lock:
            self._cleared += 1
            self._drop()

    def suspend(self):
        self.suspended = True
        self.clear()

    def resume(self):
        self.suspended = False

    def _expire(self):
        checked = 0.0
        while True:
            with self._lock:
                if self._thread is not threading.current_thread():
                    break  # Its question took too long and all was dropped. What was kept since has its own thread.
                now = time.monotonic()
                if not self._kept or now >= self._used + self.idle_seconds:
                    self._drop()
                    self._thread = None
                    break
                # A read checks for itself, so only quiet time counts.
                wake = min(max(self._used, checked) + self.recheck_seconds, self._used + self.idle_seconds)
                identity, still = self._identity, self._still
            if now < wake:
                time.sleep(wake - now)
                continue
            try:
                overdue = threading.Timer(self.answer_seconds, self._abandon, (threading.current_thread(),))
                overdue.daemon = True
                overdue.start()  # A dead network can leave the question hanging for much longer than IDLE_SECONDS.
                try:
                    unchanged = still()
                finally:
                    overdue.cancel()
            except Exception:
                unchanged = False
            checked = time.monotonic()
            if not unchanged:
                with self._lock:
                    if self._identity == identity:
                        self._drop()
        gc.collect()  # A failed read's traceback can hold the state in a cycle nothing else would collect while idle.

    def _abandon(self, thread):
        with self._lock:
            if self._thread is not thread:
                return
            self._drop()
            self._thread = None
        gc.collect()


CACHE = SnapshotCache()
os.register_at_fork(after_in_child=CACHE._reset)
