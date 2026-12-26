"""Bring what snapshot_cache keeps from one database snapshot to a later one by reading only what was published between.

Used only when everything in between was a plain addition or change; anything else returns None and the caller loads the
workspace again. Refused: a withdrawal or removal, a purge, a restricted source, a source row that existed before and
changed, direct SQL that moved seq or touched a row of any table that was read, a replaced or restored history, a
rewritten receipt, and any changed row that is, or cites something, the role may not see.

Why the access sets need no recomputing: what a role may not see is the smallest set holding the withdrawn and
restricted sources and every row that depends on a member (postgres_store._filter). When no changed row is in the set
or depends on a member, before or after, every row that is in it is still in it for the same reasons, and none joins.
So the sets, the withheld records and every unchanged row stay as they were. tests/test_snapshot_cache.py compares the
result with a cold load over generated histories, for every scope and role.

Nothing kept is edited: a changed collection is a new dict, so requests still reading the old one are undisturbed.
"""
import withdrawn_support

# Past these a full load is about as cheap, and safer.
MAX_PUBLICATIONS, MAX_ROWS = 200, 2000
SOURCES = ('inputs', 'source_registry')  # The collections, with the withdrawals refused here, that name a source's path.


class Changes:
    """The rows published between two snapshots, all plain additions or changes."""

    def __init__(self, tips, rows, paths, sources, receipts):
        self.tips = tips  # {scope: (revision, seq)}, only scopes that published
        self.rows = rows  # [(scope, collection, key, payload)], each record once, as it is now
        self.paths = paths  # {(path, source ID)} in every version published, also one replaced since
        self.sources = sources  # [(source ID, path, allowed roles, what its metadata cites)], all new
        self.receipts = receipts  # {scope: {operation ID: receipt}}, all new

    def apply(self, kept, sizes):
        """The kept {slot: (value, size)} as they are in the later snapshot, or None. sizes(rows) estimates memory."""
        found = {}
        for slot, (value, size) in kept.items():
            kind, scope, role = slot
            if any(role not in roles for _, _, roles, _ in self.sources):
                return None
            if kind == 'state':
                advanced = self._state(scope, value, sizes)
            elif kind in ('authorization', 'restricted'):
                advanced = None if self._reaches(value) else (value, 0)
            elif kind == 'path_bindings':
                advanced = self._bindings(value, sizes)
            else:
                advanced = None
            if advanced is None:
                return None
            found[slot] = (advanced[0], size + advanced[1])
        return found

    def _reaches(self, hidden):
        """Whether a new source is, or cites, one of the hidden IDs."""
        return any(key in hidden or not cites.isdisjoint(hidden) for key, _, _, cites in self.sources)

    def _state(self, scope, loaded, sizes):
        _, _, kept, receipts = loaded
        hidden = kept.hidden
        if self._reaches(hidden):
            return None
        if scope not in self.tips:
            return loaded, 0
        state, copied, added = dict(kept), set(), []
        for owner, collection, key, payload in self.rows:
            if owner != scope:
                continue
            if collection == '__fields__':
                state.setdefault(key, {})  # Only a new, empty collection gets here (between).
                continue
            if key in hidden or not withdrawn_support.dependencies(payload).isdisjoint(hidden):
                return None
            if collection not in copied:
                state[collection] = dict(state.get(collection, {}))
                copied.add(collection)
            state[collection][key] = payload
            added.append(payload)
        revision, seq = self.tips[scope]
        new = self.receipts.get(scope, {})
        if not new.keys().isdisjoint(receipts):
            return None
        snapshot = type(kept)(kept._store, revision, state, seq)
        snapshot.withheld_records, snapshot.hidden = kept.withheld_records, hidden
        return (revision, revision, snapshot, {**receipts, **new}), sizes([*added, *new.values()])

    def _bindings(self, bindings, sizes):
        named = self.paths | {(path, key) for key, path, _, _ in self.sources if path is not None}
        if not named:
            return bindings, 0
        found = dict(bindings)
        for path, key in named:
            found[path] = sorted({*found.get(path, ()), key})
        return found, sizes([[path, key] for path, key in named])


def _tally(versions):
    """(count, sum) from PostgresStore._row_versions' text."""
    count, total = versions.split(':')
    return int(count), int(total)


def between(conn, workspace, old, new, collections):
    """The Changes from identity old to identity new (PostgresStore._snapshot_identity), or None when only a full load
    is safe. conn reads new's snapshot."""
    (*place, before, revisions, versions), (*same, after, current, now) = old, new
    if place != same or not 0 < after - before <= MAX_PUBLICATIONS:
        return None
    published = conn.execute(
        'SELECT e.seq,e.scope,e.revision,e.operation_id,e.kind,e.metadata,r.parent FROM gizmo_pg_events e '
        'JOIN gizmo_pg_revisions r ON r.workspace=e.workspace AND r.revision=e.revision '
        'WHERE e.workspace=%s AND e.seq>%s ORDER BY e.seq', (workspace, before)).fetchall()
    # One publication for every step of seq, each following the revision kept or the one before it: nothing moved seq
    # by hand, and this is the history that was kept, not a restored one that reached the same numbers.
    if [row[0] for row in published] != list(range(before + 1, after + 1)):
        return None
    reached, tips, expected = dict(item.split('=', 1) for item in revisions), {}, {}
    for seq, scope, revision, _, kind, metadata, parent in published:
        if kind != 'publication' or parent != reached.get(scope) or metadata.get('removed_records') != 0:
            return None
        reached[scope], tips[scope], expected[seq] = revision, (revision, seq), metadata.get('changed_records')
    if reached != dict(item.split('=', 1) for item in current):
        return None
    if any(type(count) is not int for count in expected.values()) or sum(expected.values()) > MAX_ROWS:
        return None

    written = conn.execute(
        "SELECT seq,scope,collection,record_id,payload IS NULL,CASE WHEN jsonb_typeof(payload->'path')='string' "
        "THEN payload->>'path' END,xmin::text::bigint FROM gizmo_pg_record_versions WHERE workspace=%s AND seq>%s",
        (workspace, before)).fetchall()
    keys, paths, history = set(), set(), []
    for seq, scope, collection, key, removed, path, version in written:
        if removed or collection.startswith('withdrawn_') or seq not in expected \
                or collection != '__fields__' and collection not in collections:
            return None
        expected[seq] -= 1
        keys.add((scope, collection, key))
        if scope == 'core' and collection in SOURCES:
            history.append(version)
            if path is not None:
                paths.add((path, key))
    if any(expected.values()):
        return None

    # The rows themselves come from the tables a full load reads, each by its key.
    named = [list(column) for column in zip(*sorted(keys))] or [[], [], []]
    match = ('JOIN unnest(%s::text[],%s::text[],%s::text[]) AS k(scope,collection,record_id) ON t.scope=k.scope '
             'AND t.collection=k.collection AND t.record_id=k.record_id WHERE t.workspace=%s')
    rows = conn.execute('SELECT t.scope,t.collection,t.record_id,t.payload,t.xmin::text::bigint FROM gizmo_pg_records t '
                        + match, (*named, workspace)).fetchall()
    if len(rows) != len(keys) or any(row[1] == '__fields__' and row[3].get('collection') is not True for row in rows):
        return None  # Removed by hand, or a value of the whole scope, such as its format.
    # What each changed record's row was before: a publication writes a record and its version in one transaction.
    replaced = [version for *_, removed, version in conn.execute(
        'SELECT DISTINCT ON(t.scope,t.collection,t.record_id) t.scope,t.payload IS NULL,t.xmin::text::bigint '
        'FROM gizmo_pg_record_versions t ' + match + ' AND t.seq<=%s ORDER BY t.scope,t.collection,t.record_id,t.seq DESC',
        (*named, workspace, before)).fetchall() if not removed]
    added = conn.execute('SELECT source_id,path,withdrawn,allowed_roles,metadata,xmin::text::bigint FROM gizmo_pg_sources '
                         'WHERE workspace=%s AND source_id=ANY(%s)',
                         (workspace, sorted({key for scope, collection, key in keys
                                             if scope == 'core' and collection in SOURCES}))).fetchall()
    if any(withdrawn for _, _, withdrawn, *_ in added):
        return None
    receipts, issued = {}, []
    for scope, key, *values, withdrawn, version in conn.execute(
            'SELECT t.scope,t.operation_id,t.fingerprint,t.revision,t.parent,t.result,t.withdrawn_by,t.xmin::text::bigint '
            'FROM gizmo_pg_receipts t JOIN unnest(%s::text[],%s::text[]) AS k(scope,operation_id) '
            'ON t.scope=k.scope AND t.operation_id=k.operation_id WHERE t.workspace=%s',
            ([row[1] for row in published], [row[3] for row in published], workspace)).fetchall():
        if withdrawn:
            return None
        receipts.setdefault(scope, {})[key] = dict(zip(('fingerprint', 'revision', 'parent', 'result'), values))
        issued.append(version)
    if len(issued) != len(published):
        return None

    # Every other row of every table that was read must be the very row that was kept: taking the rows above out of
    # the current counts and sums, and putting back the ones they replaced, must give the old ones. A source that
    # already existed, a rewritten receipt and any edit by hand fail this.
    taken = ([row[-1] for row in added], [row[-1] for row in rows], issued, history)
    for table, (was, is_now, out) in enumerate(zip(versions, now, taken, strict=True)):
        back = replaced if table == 1 else []
        (old_count, old_sum), (count, total) = _tally(was), _tally(is_now)
        if (count - len(out) + len(back), total - sum(out) + sum(back)) != (old_count, old_sum):
            return None
    return Changes(tips, [row[:4] for row in rows], paths,
                   [(key, path, roles, withdrawn_support.refs(metadata)) for key, path, _, roles, metadata, _ in added], receipts)
