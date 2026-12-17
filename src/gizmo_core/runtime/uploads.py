"""One-time upload links: a path for a photo's or PDF's bytes that the assistant never handles.

A link is operational state until a file is saved through it. It lives in a private SQLite file beside the
workspace's originals folder, never in the workspace: it is no input, has no revision or receipt, and never
appears in search, lists or exports. Only a hash of the link's secret is kept. When the first file is saved,
the upload becomes a permanent workspace record (state["uploads"]), written in the same publication as the
file. A link that ends with nothing saved is deleted KEEP_UNUSED_DAYS after it expires.

The upload ID identifies the record to a connection that can already read the workspace and grants nothing;
the secret in the link is separate random bits and can't be worked out from it.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

LINK_MINUTES = 15
MAX_LINK_MINUTES = 60
MAX_FILES = 10
KEEP_UNUSED_DAYS = 7
MAX_WAIT = 200
POLL_SECONDS = 0.5
WAITS_PER_CLIENT = 2
RECEIVING_STALE_SECONDS = 600  # an interrupted submission may be retried after this
RECENT = 20
STATUSES = ("waiting", "receiving", "complete", "partly_complete", "expired", "cancelled")
FINISHED = {"complete", "partly_complete", "expired", "cancelled"}
NOT_SET_UP = ("Uploads are not set up on this Gizmo: the operator runs gizmo-core serve-uploads with "
              "--public-url. Tell the user the file can't be sent this way yet.")
NO_REASON = ("No reason was given. After the files are saved, offer once to add why they were saved "
             "(update_upload); if the user doesn't say, leave it.")
_ID = re.compile(r"upload-[0-9a-f]{16}\Z")
_SECRET = re.compile(r"[A-Za-z0-9_-]{32,64}\Z")
CLOCK = time.time  # tests replace it

_waiting = {}
_waiting_lock = threading.Lock()


def now():
    return CLOCK()


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def secret_hash(secret):
    return hashlib.sha256(secret.encode("ascii", "replace")).hexdigest()


def check_id(upload_id):
    if not isinstance(upload_id, str) or not _ID.fullmatch(upload_id.strip()):
        raise ValueError("Give an upload ID as create_upload_link returned it (upload-…).")
    return upload_id.strip()


def well_formed_secret(secret):
    return isinstance(secret, str) and bool(_SECRET.fullmatch(secret))


def folder(store):
    """The private folder beside the workspace's originals that holds link state."""
    import image_capture
    return image_capture.Originals(store).root.parent / "gizmo-uploads-v1"


class Links:
    """The operational link table. Each call opens its own short connection: nothing waits holding one."""

    def __init__(self, store, *, create=True):
        self.folder = folder(store)
        self.path = self.folder / "links.sqlite3"
        self.create = create

    @contextmanager
    def _db(self):
        if not self.path.exists():
            if not self.create:
                raise FileNotFoundError(self.path)
            self.folder.mkdir(mode=0o700, parents=False, exist_ok=True)
        if self.folder.is_symlink() or self.folder.stat().st_mode & 0o077:
            raise PermissionError("The upload link folder must be a private directory.")
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=10, isolation_level=None)) as db:
            # A deleted link's reason and context are overwritten, not left in free pages or a write-ahead log.
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("CREATE TABLE IF NOT EXISTS links (upload_id TEXT PRIMARY KEY, secret_hash TEXT UNIQUE NOT NULL, "
                       "created REAL NOT NULL, expires REAL NOT NULL, status TEXT NOT NULL, context TEXT NOT NULL, "
                       "attempt TEXT, claimed REAL, finished REAL, saved INTEGER NOT NULL DEFAULT 0)")
            db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            yield db

    def setting(self, key):
        try:
            with self._db() as db:
                row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        except FileNotFoundError:
            return None
        return row[0] if row else None

    def configure(self, key, value):
        with self._db() as db:
            db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                       (key, value))

    def add(self, context, minutes):
        upload_id = "upload-" + secrets.token_hex(8)
        secret = secrets.token_urlsafe(24)  # 192 random bits, independent of the upload ID
        created = now()
        with self._db() as db:
            self._purge(db)
            db.execute("INSERT INTO links (upload_id, secret_hash, created, expires, status, context) "
                       "VALUES (?, ?, ?, ?, 'waiting', ?)",
                       (upload_id, secret_hash(secret), created, created + minutes * 60, json.dumps(context)))
        return upload_id, secret, created + minutes * 60

    @staticmethod
    def _purge(db):
        """Delete links that ended with nothing saved, KEEP_UNUSED_DAYS after they expired."""
        db.execute("DELETE FROM links WHERE saved = 0 AND expires < ?", (now() - KEEP_UNUSED_DAYS * 86400,))

    @staticmethod
    def _row(found):
        if found is None:
            return None
        keys = ("upload_id", "secret_hash", "created", "expires", "status", "context", "attempt", "claimed",
                "finished", "saved")
        row = dict(zip(keys, found))
        row["context"] = json.loads(row["context"])
        row["attempt"] = json.loads(row["attempt"]) if row["attempt"] else None
        if row["status"] == "waiting" and now() >= row["expires"]:
            row["status"] = "expired"
        return row

    def get(self, upload_id):
        try:
            with self._db() as db:
                self._purge(db)
                return self._row(db.execute("SELECT * FROM links WHERE upload_id = ?", (upload_id,)).fetchone())
        except FileNotFoundError:
            return None

    def by_secret(self, secret):
        """The link a secret opens while it can still take a submission, or None (used, expired, cancelled,
        unknown and busy all look the same to the caller)."""
        if not well_formed_secret(secret):
            return None
        with self._db() as db:
            row = self._row(db.execute("SELECT * FROM links WHERE secret_hash = ?", (secret_hash(secret),)).fetchone())
        if row is None or not self._open(row):
            return None
        return row

    @staticmethod
    def _open(row):
        if row["status"] == "waiting":
            return True
        # An interrupted submission (the process stopped while saving) may be retried once it is stale.
        return (row["status"] == "receiving" and now() < row["expires"] + RECEIVING_STALE_SECONDS
                and now() - (row["claimed"] or 0) > RECEIVING_STALE_SECONDS)

    def claim(self, secret):
        """Mark the link's one submission as receiving, atomically, so two submissions can't both run."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._row(db.execute("SELECT * FROM links WHERE secret_hash = ?",
                                           (secret_hash(secret),)).fetchone()) if well_formed_secret(secret) else None
                if row is None or not self._open(row):
                    db.execute("ROLLBACK")
                    return None
                db.execute("UPDATE links SET status = 'receiving', claimed = ? WHERE upload_id = ?",
                           (now(), row["upload_id"]))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        row["status"] = "receiving"
        return row

    def progress(self, upload_id, files, saved):
        with self._db() as db:
            db.execute("UPDATE links SET attempt = ?, saved = ? WHERE upload_id = ?",
                       (json.dumps(files), int(saved), upload_id))

    def finish(self, upload_id, status, files, saved, context=None):
        with self._db() as db:
            if context is None:
                db.execute("UPDATE links SET status = ?, attempt = ?, saved = ?, finished = ? WHERE upload_id = ?",
                           (status, json.dumps(files), int(saved), now() if status != "waiting" else None, upload_id))
            else:
                db.execute("UPDATE links SET status = ?, attempt = ?, saved = ?, finished = ?, context = ? "
                           "WHERE upload_id = ?", (status, json.dumps(files), int(saved),
                                                   now() if status != "waiting" else None, json.dumps(context), upload_id))

    def update_context(self, upload_id, changes):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            found = db.execute("SELECT context FROM links WHERE upload_id = ?", (upload_id,)).fetchone()
            if found is None:
                db.execute("ROLLBACK")
                return False
            db.execute("UPDATE links SET context = ? WHERE upload_id = ?",
                       (json.dumps({**json.loads(found[0]), **changes}), upload_id))
            db.execute("COMMIT")
        return True

    def cancel(self, upload_id):
        with self._db() as db:
            return db.execute("UPDATE links SET status = 'cancelled', finished = ? WHERE upload_id = ? AND "
                              "status = 'waiting' AND expires > ?", (now(), upload_id, now())).rowcount == 1

    def recent(self, limit=RECENT):
        try:
            with self._db() as db:
                self._purge(db)
                rows = db.execute("SELECT * FROM links ORDER BY created DESC LIMIT ?", (limit,)).fetchall()
        except FileNotFoundError:
            return []
        return [self._row(row) for row in rows]


def public_url(store):
    return Links(store, create=False).setting("public_url")


def link_for(base, secret):
    return base.rstrip("/") + "/u/" + secret


@contextmanager
def wait_slot(client):
    """At most WAITS_PER_CLIENT waiting calls per client at once; yields whether this one may wait."""
    with _waiting_lock:
        allowed = _waiting.get(client, 0) < WAITS_PER_CLIENT
        if allowed:
            _waiting[client] = _waiting.get(client, 0) + 1
    try:
        yield allowed
    finally:
        if allowed:
            with _waiting_lock:
                _waiting[client] -= 1
                if not _waiting[client]:
                    del _waiting[client]


def record_view(record, link=None):
    """What get_upload shows of an upload: its record, or the link's state while nothing is saved."""
    view = {k: v for k, v in record.items() if k != "secret_hash"}
    if not view.get("why"):
        view["why"] = None
        view["why_note"] = "No reason was given."
    if link is not None and view.get("status") in ("waiting", "receiving"):
        # A submission that never finished: the link says whether it can still be retried or has expired.
        view["status"] = link["status"]
    return view


def link_view(link):
    context = link["context"]
    view = {"upload_id": link["upload_id"], "status": link["status"], "created": iso(link["created"]),
            "expires": iso(link["expires"]), **{k: v for k, v in context.items() if v not in (None, [], "")},
            "files": link["attempt"] or []}
    if link["finished"]:
        view["finished"] = iso(link["finished"])
    if not context.get("why"):
        view["why"] = None
        view["why_note"] = "No reason was given."
    if not link["saved"]:
        view["saved"] = 0
        if link["status"] in ("expired", "cancelled"):
            view["nothing_saved"] = (f"Nothing was saved through this link. It is deleted {KEEP_UNUSED_DAYS} days "
                                     "after it expired, with its reason and context.")
    return view
