"""The original bytes of images, PDFs and videos, kept in a PostgreSQL workspace's own database.

A workspace keeps them as files until the operator moves them (gizmo-core-postgres move-originals). The location
is one row in the database, so every process and profile serving the workspace agrees on it. In the database, an
original commits in the transaction that publishes its record, and database grants decide who may read, add or
erase one: a login needs no access to any folder.
"""
import image_capture
import input_capture
from store import Conflict

LOCATIONS = ("files", "database")


def location(store, conn=None):
    if conn is None:
        with store._connect() as conn:
            return location(store, conn)
    if conn.execute("SELECT to_regclass('gizmo_pg_original_location')").fetchone()[0] is None:
        return "files"  # A database from before this schema.
    row = conn.execute("SELECT location FROM gizmo_pg_original_location WHERE workspace=%s", (store.workspace,)).fetchone()
    return row[0] if row else "files"


def read(store, conn, source_id):
    row = conn.execute("SELECT content FROM gizmo_pg_originals WHERE workspace=%s AND source_id=%s",
                       (store.workspace, source_id)).fetchone()
    return bytes(row[0]) if row else None


def _insert(store, conn, source_id, raw, original):
    """Add one original. An existing one is never replaced: it must be the same bytes."""
    image_capture.Originals.verified(raw, original)
    conn.execute("INSERT INTO gizmo_pg_originals(workspace,source_id,sha256,size_bytes,content) VALUES (%s,%s,%s,%s,%s) "
                 "ON CONFLICT DO NOTHING", (store.workspace, source_id, original["sha256"], len(raw), raw))
    kept = conn.execute("SELECT sha256 FROM gizmo_pg_originals WHERE workspace=%s AND source_id=%s",
                        (store.workspace, source_id)).fetchone()
    if kept != (original["sha256"],):
        raise Conflict("Different original bytes are already kept under this source ID.")


def publish(store, conn, originals):
    """Add a save's originals inside its own transaction, which holds the workspace row lock."""
    if location(store, conn) != "database":
        raise Conflict("This workspace's originals just moved out of its database; retry with the same operation_id.")
    for source_id, (raw, original) in originals.items():
        _insert(store, conn, source_id, raw, original)


def erase(store, source_id):
    """Erase one original from the database, if this login may. Return whether it is gone."""
    with store._connect() as conn:
        if conn.execute("SELECT to_regclass('gizmo_pg_originals')").fetchone()[0] is None:
            return True
        key = (store.workspace, source_id)
        if conn.execute("SELECT has_table_privilege('gizmo_pg_originals','DELETE')").fetchone()[0]:
            conn.execute("DELETE FROM gizmo_pg_originals WHERE workspace=%s AND source_id=%s", key)
        return conn.execute("SELECT 1 FROM gizmo_pg_originals WHERE workspace=%s AND source_id=%s", key).fetchone() is None


def current(store, conn):
    """What each original a current record names must be: {source ID: its recorded size and hash}."""
    rows = conn.execute("SELECT payload FROM gizmo_pg_records WHERE workspace=%s AND scope='core' AND collection='inputs' "
                        "AND payload->>'capture_kind'='original_media'", (store.workspace,))
    return {row["source_id"]: input_capture.original(row) for row, in rows}


def is_current(store, conn, source_id):
    return conn.execute("SELECT 1 FROM gizmo_pg_records WHERE workspace=%s AND scope='core' AND collection='inputs' "
                        "AND record_id=%s", (store.workspace, source_id)).fetchone() is not None


def _stored(store, conn):
    return dict(conn.execute("SELECT source_id,sha256 FROM gizmo_pg_originals WHERE workspace=%s", (store.workspace,)).fetchall())


def _lock(store, conn):
    """Hold off every save: each takes this row before it publishes."""
    conn.execute("SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s FOR UPDATE", (store.workspace,))


def _operator(store):
    if store.role != "operator":
        raise PermissionError("Moving or cleaning up originals requires the operator profile.")


def move(store, target):
    """Copy every current original to the target, check each copy, then switch the workspace to it.

    Most copying happens while the workspace stays in use. The switch takes the lock every save takes, copies what
    was saved meanwhile and changes the location. The earlier copies stay until clean-originals --unused-copies.
    A failure leaves the location as it was, and running it again carries on."""
    _operator(store)
    if target not in LOCATIONS:
        raise ValueError("Originals are kept in files or in the database.")
    with store._connect() as conn:
        store.ensure_schema(conn)
    vault = image_capture.Originals(store)
    with store._connect() as conn:
        source, wanted = location(store, conn), current(store, conn)
    if source == target:
        return {"location": target, "moved": False, "originals": len(wanted)}
    checked = set()

    def copy(conn, source_id, original):
        if target == "database":
            _insert(store, conn, source_id, vault.read_file(source_id, original), original)
        else:
            raw = vault.verified(read(store, conn, source_id), original)
            vault.put_file(source_id, raw, original)
            vault.read_file(source_id, original)
        checked.add(source_id)

    for source_id, original in wanted.items():
        with vault.files_lock(), store._connect() as conn:
            if is_current(store, conn, source_id):  # Not withdrawn since the list was read.
                copy(conn, source_id, original)
    with vault.files_lock(), store._connect() as conn:
        _lock(store, conn)
        if location(store, conn) != source:
            raise Conflict("Another move changed where the originals are; nothing was switched.")
        wanted = current(store, conn)
        for source_id, original in wanted.items():
            if source_id not in checked:
                copy(conn, source_id, original)
        if target == "database":
            stored = _stored(store, conn)
            missing = [key for key, original in wanted.items() if stored.get(key) != original["sha256"]]
        else:
            missing = [key for key in wanted if not (vault.root / key).is_file()]
        if missing:
            raise Conflict(f"{len(missing)} originals were not copied, such as {missing[0]}; nothing was switched.")
        conn.execute("INSERT INTO gizmo_pg_original_location(workspace,location) VALUES (%s,%s) "
                     "ON CONFLICT(workspace) DO UPDATE SET location=EXCLUDED.location", (store.workspace, target))
    return {"location": target, "moved": True, "originals": len(wanted),
            "earlier_copies": f"kept in {source}; check the workspace and a new backup, then run clean-originals "
                              "--unused-copies"}


def clean(store, unused_copies=False):
    """Erase stored originals no current record names, in the database and the folder; with unused_copies, also
    the copies a move left behind. Every original in use is checked first, so the last good copy is never erased."""
    _operator(store)
    vault = image_capture.Originals(store)
    with vault.files_lock(), store._connect() as conn:
        _lock(store, conn)
        where, wanted = location(store, conn), current(store, conn)
        ready = conn.execute("SELECT to_regclass('gizmo_pg_originals')").fetchone()[0] is not None
        if unused_copies:
            for source_id, original in wanted.items():
                if where == "database":
                    vault.verified(read(store, conn, source_id), original)
                else:
                    vault.read_file(source_id, original)
        keep = {place: set() if unused_copies and place != where else set(wanted) for place in LOCATIONS}
        rows = [key for key in (_stored(store, conn) if ready else ()) if key not in keep["database"]]
        if rows:
            conn.execute("DELETE FROM gizmo_pg_originals WHERE workspace=%s AND source_id=ANY(%s)", (store.workspace, rows))
        files = [path.name for path in vault.root.glob("input-*") if path.name not in keep["files"]]
        for name in files:
            vault.erase_file(name)
    return {"location": where, "originals": len(wanted), "erased_from_database": len(rows), "erased_files": len(files)}
