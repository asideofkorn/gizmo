"""Authoritative local PostgreSQL adapter; no Git commands or operational files.

Validators still consume a Snapshot, but each durable record, file version,
receipt, job lifecycle and publication is relational. Domain validation executes
outside database transactions. Publication locks only for CAS and SQL writes.
"""
from contextlib import contextmanager
import copy
import functools
import hashlib
import json
import marshal
import re
import os
import random
import time
from pathlib import Path
import uuid

import provenance
import read_session
import request_metrics
import search_terms
import snapshot_cache
import snapshot_changes
import withdrawn_support
from store import Conflict, Snapshot, _encode, _path, counted, since_filter, write_conflict

SCOPES = ('core', 'evolution', 'work')
# How often a write is re-validated against fresh state after a concurrent
# publication in its scope won the race to commit (see PostgresStore.transact).
WRITE_ATTEMPTS = 24
# Up to these, _denied_among asks for the few source rows it needs; past them it reads the table once instead.
LOOKUP_IDS, LOOKUP_ROUNDS = 500, 8
def _task_reads(payload, old):
    """The records a task edit or status change reads, or None when it reads more than this
    check can cover. Its outcome is the task row (the stored task), its visibility (a
    withdrawal tombstone for the task) and the requested change; nothing else is read unless
    it quotes evidence (the source text) or edits a legacy task derived from a pending
    observation (the observation), and those stay strict."""
    task = payload.get('task_id')
    if not isinstance(task, str) or ('personal_tasks', task) not in old:
        return None
    if any(payload.get(field) is not None for field in ('priority_evidence', 'due_evidence')):
        return None
    return {('personal_tasks', task), ('withdrawn_records', task)}


# Operations whose stale expected_revision is checked per record, each with the records
# its outcome reads. A stale revision is accepted only when none of those records, and no
# record or file the write changes, moved since. An operation belongs here only when a
# test shows its outcome depends on nothing else (tests/test_postgres_store.py,
# PerRecordConcurrencyTests and TransactRuleTests). The reads function returns None
# when a particular write reads more than it can name; that write keeps the whole-scope
# check. Every other operation keeps the whole-scope check: a stale revision is refused.
# Keyed by scope and the payload's operation name ('tool' in Core, 'method' in Evolution).
PER_RECORD_OPERATIONS = {
    ('core', 'update_task'): _task_reads,
    ('core', 'set_task_status'): _task_reads,
}
# Whatever its operation, a write whose payload carries an approval keeps the whole-scope check.
APPROVAL_FIELDS = ('approval', 'approved_by', 'approval_sources', 'standing_rule')


def _raced(message):
    """A Conflict raised because another publication committed while a load, a
    snapshot read or a write was in progress. PostgresStore.transact retries it on
    fresh state; everywhere else it is an ordinary Conflict of the same type, so
    logs and retry policies that key on the error type see no difference."""
    error = Conflict(message)
    error.retry_on_fresh_state = True
    return error

ROLES = {'operator', 'reader', 'proposer', 'reviewer'}
COLLECTIONS = {
    'inputs':'input', 'entities':'entity', 'events':'observation', 'personal_tasks':'task',
    'claims':'claim', 'domains':'contract', 'candidates':'candidate', 'repairs':'repair',
    'jobs':'job', 'work_items':'job', 'batches':'batch', 'source_registry':'source',
    'withdrawn_inputs':'withdrawal', 'withdrawn_records':'withdrawal',
    'identity_judgements':'identity', 'identity_decisions':'identity', 'proposals':'proposal',
    # Added without a schema change: a record each, so withdrawal and purging act on one rule or proposal.
    'standing_rules':'extension', 'claim_proposals':'extension', 'claim_changes':'extension',
    'retired_claims':'extension', 'contract_approvals':'extension', 'contract_additions':'extension',
    # An upload's file entries name their inputs as source_id, so a record that still names a withdrawn file is
    # withheld and its earlier versions are purged; Core drops the ID from the entry when the file is withdrawn.
    'uploads':'extension',
}


def _revision():
    return 'pg:' + uuid.uuid4().hex


def _json(value):
    from psycopg.types.json import Jsonb
    # Force finite JSON and a stable byte representation before opening a write.
    return Jsonb(json.loads(_encode(value)))


def _independent(rows):
    """A copy that shares nothing with rows, so a write's changes can be told from what it loaded. marshal copies the
    plain JSON values a load returns several times faster than deepcopy, exactly (types, floats, key order). It refuses
    a subclass, any other object and very deep nesting, which deepcopy then copies. Never stored or sent."""
    try:
        return marshal.loads(marshal.dumps(rows))
    except ValueError:
        return copy.deepcopy(rows)


# One definition of what a payload cites, shared with withdrawn_support so both stores judge a record by the
# same edges: the reader's view (_filter) and the stubs of withheld records (_withheld) use it.
_refs = withdrawn_support.refs
_dependencies = withdrawn_support.dependencies


def _edges(state):
    """What each record depends on, by (collection, key): one walk per record, for _filter and _withheld to share."""
    return {(collection,key):_dependencies(row) for collection in COLLECTIONS if not collection.startswith('withdrawn_')
            and isinstance(state.get(collection),dict) for key,row in state[collection].items()}


def _reaching(seed, edges):
    """The seed IDs and every ID that depends on one of them, however far. edges is a list of (ID, what it depends on)."""
    reached = set(seed)
    while True:
        following = {key for key,found in edges if key not in reached and not found.isdisjoint(reached)}
        if not following:
            return reached
        reached |= following


def _redact(value,denied):
    if isinstance(value,list):
        return [_redact(item,denied) for item in value]
    if not isinstance(value,dict):
        return value
    direct=any(isinstance(value.get(key),str) and value[key] in denied for key in ('source_id','input_id'))
    bound=any(_refs(value.get(key)) & denied or (isinstance(value.get(key),list) and any(isinstance(item,str) and item in denied for item in value[key]))
              for key in ('sources','source_bindings','source_ids'))
    if direct or bound:
        safe={key:item for key,item in value.items() if key in ('source_id','input_id','revision','locator','work_id','claim_id','candidate_id','batch_id','operation_id')}
        safe['status']='withdrawn' if value.get('status')=='withdrawn' else 'unavailable'
        return safe
    return {key:_redact(item,denied) for key,item in value.items()}


def _rows_bytes(rows):
    try:
        return snapshot_cache.OBJECT_FACTOR * sum(len(marshal.dumps(row,2)) for row in rows)
    except ValueError:  # Nested too deeply to measure: too large to keep, never a failed read.
        return float('inf')


def _state_bytes(loaded):
    """About what a loaded state takes in memory: cheap next to loading it (some 3% of the time)."""
    _,_,state,receipts = loaded
    rows = [row for value in state.values() for row in (value.values() if isinstance(value,dict) else [value])]
    return _rows_bytes([*rows,*receipts.values()]) + _set_bytes(state.hidden)


def _set_bytes(ids):
    return sum(len(key) + 120 for key in ids)


def _bindings_bytes(bindings):
    return sum(len(path) + 200 + _set_bytes(ids) for path,ids in bindings.items())


class _Connection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, *args, **kwargs):
        request_metrics.count('postgres_queries')
        request_metrics.count('database_queries')
        with request_metrics.span('postgres_query'):
            return self.connection.execute(*args, **kwargs)


class PostgresSnapshot(Snapshot):
    def __init__(self, store, revision, state, seq):
        super().__init__(store, revision, state)
        self.seq = seq
        self.hidden = frozenset()  # Every ID the load left out for this role (_filter), for snapshot_changes.
        self._file_cache = None
        self._file_cache_token = None
        # Files fetched by prefix or explicit path before any full load. Same
        # authorization and integrity checks; never treated as a complete listing.
        self._partial_files = {}
        self._partial_prefixes = {}
        # The latest prefetch_sources batch: {(path, revision): (file revision, bytes)}.
        self._source_files = {}

    def source_revision(self, path):
        row = self._store._file(_path(path), self._revision)
        return row[0]

    def source_bytes(self, path, revision):
        if not self._store._ancestor(revision, self._revision):
            raise ValueError('Source revision is outside this workspace history.')
        return (self._source_files.get((_path(path), revision)) or self._store._file(path, revision))[1]

    def prefetch_sources(self, wanted):
        """Fetch together the files that source_bytes(path, revision) and read_bytes(path) are about to ask for.

        Each call replaces the last batch, so a long run of checks holds one batch at a time. A file left out
        (denied, missing, damaged, or at a revision outside this history) keeps its single-file outcome."""
        if read_session.CURRENT.get() is not None:  # only one request's shared snapshot makes a batch safe to reuse
            self._source_files = self._store._files_at(wanted, self._revision)

    def records_at(self, collection, wanted):
        """{(ID, revision): payload} for the wanted records of historical_state(revision)[collection]."""
        return self._store._records_at(collection, wanted, self._revision)

    def read_bytes(self, path):
        _path(path)
        if path in self._changes:
            raw = self._changes[path]
            if raw is None:
                raise FileNotFoundError(path)
            return raw
        if self._file_cache is not None:
            self._assert_cache_current()
            row = self._file_cache.get(path)
            if row is None:
                raise FileNotFoundError(path)
            return row[1]
        if path in self._partial_files:
            self._assert_cache_current()
            return self._partial_files[path][1]
        # Paths not fetched (absent or unauthorized) keep the single-file errors.
        return (self._source_files.get((path, self._revision)) or self._store._file(path, self._revision))[1]

    def _assert_cache_current(self):
        token=read_session.memo('postgres_permission_epoch',(str(self._store.root),self._store.workspace),self._store.guard_token)
        if self._file_cache_token is not None and token!=self._file_cache_token:
            raise _raced('Snapshot authorization changed; acquire a fresh snapshot.')
        return token

    def _fetch_files(self, condition='', params=()):
        """Latest retained bytes at this snapshot, optionally restricted by a path condition."""
        token=self._assert_cache_current()
        found={}
        with self._store._connect() as conn:
            rows = conn.execute('SELECT path,revision,content,sha256 FROM (SELECT DISTINCT ON(path) path,revision,content,sha256 '
                                'FROM gizmo_pg_files WHERE workspace=%s AND seq<=%s' + condition + ' ORDER BY path,seq DESC) files '
                                'WHERE content IS NOT NULL', (self._store.workspace,self.seq,*params)).fetchall()
            bindings=self._store._path_bindings(conn,{row[0] for row in rows})
            denied=self._store._denied_among(conn,{key for ids in bindings.values() for key in ids})
            for path,revision,raw,digest in rows:
                # Current and earlier source bindings both gate retained bytes.
                if not self._store._path_allowed(conn,path,denied,bindings):
                    continue
                raw=bytes(raw)
                if hashlib.sha256(raw).hexdigest()!=digest:
                    raise ValueError('Historical source failed its integrity check.')
                found[path]=(revision,raw)
        if self._file_cache_token is None:
            self._file_cache_token=token
        self._assert_cache_current()
        return found

    def prefetch(self, paths):
        """Load the given paths in one query; later read_bytes calls are served from memory."""
        if self._file_cache is not None:
            return
        wanted=sorted({p for p in paths if p not in self._partial_files and p not in self._changes})
        if not wanted:
            return
        for p in wanted:
            _path(p)
        self._partial_files.update(self._fetch_files(' AND path = ANY(%s)', (wanted,)))

    def exists(self, path):
        # A prefix listing of the path itself fetches only its own rows.
        return path in self.paths(path)

    def paths(self, prefix=''):
        if prefix:
            _path(prefix.rstrip('/'))
        if self._file_cache is None and prefix:
            # A prefix listing needs only matching rows, not every retained file.
            if prefix not in self._partial_prefixes:
                escaped=prefix.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')
                found=self._fetch_files(" AND path LIKE %s ESCAPE '\\'", (escaped+'%',))
                self._partial_files.update(found)
                self._partial_prefixes[prefix]=set(found)
            else:
                self._assert_cache_current()
            paths=set(self._partial_prefixes[prefix])
        else:
            if self._file_cache is None:
                self._file_cache=self._fetch_files()
            self._assert_cache_current()
            paths=set(self._file_cache)
        paths.update(p for p, raw in self._changes.items() if raw is not None)
        paths.difference_update(p for p, raw in self._changes.items() if raw is None)
        return sorted(p for p in paths if p.startswith(prefix))


class PostgresStore:
    is_postgres = True
    follow_head = False

    def __init__(self, root, scope='core', *, dsn=None, workspace=None, role='operator'):
        if scope not in SCOPES or role not in ROLES:
            raise ValueError('Unsupported PostgreSQL scope or role.')
        self.root = Path(root).resolve(strict=True)
        config_file = self.root / 'postgres.json'
        config = json.loads(config_file.read_text()) if config_file.exists() else {}
        if config.get('backend','postgresql')!='postgresql' or type(config.get('format',1)) is not int or config.get('format',1)!=1:
            raise Conflict('Unsupported PostgreSQL workspace configuration; install a compatible runtime.')
        configured_role = config.get('role', 'operator')
        if configured_role not in ROLES:
            raise ValueError('Unsupported configured connection role.')
        allowed = {configured_role, 'reader'} if configured_role != 'operator' else ROLES
        if role not in allowed:
            raise PermissionError('Connection profile does not grant this role.')
        self.workspace = workspace or config.get('workspace')
        self.dsn = dsn or os.environ.get(config.get('dsn_env', 'GIZMO_POSTGRES_DSN'))
        if not isinstance(self.workspace, str) or not self.workspace.strip() or not self.dsn:
            raise ValueError('Configure a workspace and PostgreSQL DSN environment variable.')
        self.scope, self.role = scope, role
        self.artifact_root = Path(config.get('artifact_root', str(self.root / 'originals'))).resolve()
        self.ref = 'postgres:' + scope
        self.state_path = '.gizmo-core/' + ('' if scope == 'core' else scope + '-') + 'state.json'
        self.source_guards = None
        self.clock = time.time

    @staticmethod
    def ensure_schema(conn):
        """Apply the versioned, checksummed schema idempotently; verify its version.

        Safe on a newly created empty database and on one already at this
        schema. It creates no workspace rows.
        """
        schema = Path(__file__).with_name('postgres_schema.sql').read_text()
        checksum = hashlib.sha256(schema.encode()).hexdigest()
        migration_table = conn.execute("SELECT to_regclass('gizmo_pg_migrations')").fetchone()[0]
        migrated = migration_table and conn.execute('SELECT 1 FROM gizmo_pg_migrations WHERE checksum=%s',(checksum,)).fetchone()
        if not migrated:
            conn.execute('SELECT pg_advisory_xact_lock(1847283190)')
            # Recheck after acquiring the schema migration lock. Normal
            # workspace creation never takes DDL locks on runtime tables.
            migration_table = conn.execute("SELECT to_regclass('gizmo_pg_migrations')").fetchone()[0]
            if not migration_table or not conn.execute('SELECT 1 FROM gizmo_pg_migrations WHERE checksum=%s',(checksum,)).fetchone():
                conn.execute(schema)
                conn.execute('INSERT INTO gizmo_pg_migrations(checksum) VALUES (%s)',(checksum,))
        if conn.execute('SELECT version FROM gizmo_pg_schema').fetchall()!=[(1,)]:
            raise Conflict('Unsupported PostgreSQL operational schema; install a compatible runtime.')
        return checksum

    @classmethod
    def initialize(cls, root, dsn, workspace, *, role='operator', dsn_env='GIZMO_POSTGRES_DSN'):
        """Idempotent explicit schema/bootstrap. Never migrate a Git workspace."""
        root = Path(root).resolve()
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if (root / '.git').exists():
            raise ValueError('PostgreSQL bootstrap requires a fresh non-Git workspace.')
        config = {'backend':'postgresql', 'format':1, 'workspace':workspace, 'dsn_env':dsn_env, 'role':role}
        target = root / 'postgres.json'
        if target.exists() and json.loads(target.read_text()) != config:
            raise Conflict('Workspace configuration already exists with different identity.')
        instance = cls(root, dsn=dsn, workspace=workspace, role=role)
        with instance._connect() as conn:
            cls.ensure_schema(conn)
            conn.execute('INSERT INTO gizmo_pg_workspaces(workspace) VALUES (%s) ON CONFLICT DO NOTHING', (workspace,))
            conn.execute('SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s FOR UPDATE', (workspace,))
            for scope in SCOPES:
                if conn.execute('SELECT 1 FROM gizmo_pg_scopes WHERE workspace=%s AND scope=%s', (workspace,scope)).fetchone():
                    continue
                revision = _revision()
                conn.execute('INSERT INTO gizmo_pg_revisions(workspace,scope,revision,seq) VALUES (%s,%s,%s,0)',
                             (workspace,scope,revision))
                conn.execute('INSERT INTO gizmo_pg_scopes VALUES (%s,%s,%s)', (workspace,scope,revision))
        if not target.exists():
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as file:
                json.dump(config, file, indent=2)
                file.write('\n')
        (root / 'originals').mkdir(mode=0o700, exist_ok=True)
        return instance

    # Inside a read request every query shares one read-only snapshot (see read_session).
    snapshot_reads = True

    @contextmanager
    def _connect(self, *, isolation=None):
        session = read_session.CURRENT.get()
        if session is not None and isolation is None:
            yield session.snapshot(('postgres', self.dsn, self.workspace), self._open_snapshot)[1]
            return
        import psycopg
        try:
            connection = psycopg.connect(self.dsn)
        except psycopg.Error:
            raise ConnectionError('Local PostgreSQL is unavailable; check the configured environment and health command.') from None
        if isolation is not None:
            from psycopg import IsolationLevel
            if isolation != 'repeatable read':
                raise ValueError('Unsupported snapshot isolation.')
            connection.isolation_level = IsolationLevel.REPEATABLE_READ
        with connection:
            conn = _Connection(connection)
            conn.execute("SELECT set_config('gizmo.workspace', %s, true)", (self.workspace,))
            conn.execute("SELECT set_config('statement_timeout', '15000', true)")
            conn.execute("SELECT set_config('lock_timeout', '5000', true)")
            yield conn

    def _one_view(self):
        """A connection whose queries all see one state: the request's snapshot, or a transaction of its own."""
        return self._connect(isolation=None if read_session.CURRENT.get() is not None else 'repeatable read')

    def _open_snapshot(self):
        """A read-only repeatable-read transaction: all its queries see the database as of its first query."""
        # Before anything is read: a purge by this process after this point stops the request from keeping what it reads.
        generation = snapshot_cache.CACHE.generation()
        import psycopg
        from psycopg import IsolationLevel
        try:
            connection = psycopg.connect(self.dsn)
        except psycopg.Error:
            raise ConnectionError('Local PostgreSQL is unavailable; check the configured environment and health command.') from None
        try:
            connection.isolation_level = IsolationLevel.REPEATABLE_READ
            connection.read_only = True
            conn = _Connection(connection)
            conn.cache_generation = generation
            request_metrics.count('read_snapshots')
            conn.execute("SELECT set_config('gizmo.workspace', %s, true)", (self.workspace,))
            conn.execute("SELECT set_config('statement_timeout', '15000', true)")
            conn.execute("SELECT set_config('lock_timeout', '5000', true)")
        except BaseException:
            connection.close()
            raise
        return connection, conn

    def sibling(self, scope, *, role=None):
        return type(self)(self.root, scope, dsn=self.dsn, workspace=self.workspace, role=role or self.role)

    def guard_token(self):
        with self._connect() as conn:
            row = conn.execute('SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s', (self.workspace,)).fetchone()
            if not row:
                raise ValueError('PostgreSQL workspace is not initialized.')
            return row[0]

    def _source_access(self, conn):
        """Every source as (ID, withdrawn, allowed roles, what its metadata cites), read once for both
        _denied and _restricted when a load passes it to them."""
        rows=conn.execute('SELECT source_id,withdrawn,allowed_roles,metadata FROM gizmo_pg_sources WHERE workspace=%s', (self.workspace,)).fetchall()
        return [(key,withdrawn,roles,_refs(metadata)) for key,withdrawn,roles,metadata in rows]

    def _denied(self, conn, sources=None):
        return read_session.memo('authorization', (str(self.root),self.workspace,self.role),
                                 lambda: self._reused('authorization', lambda: self._denied_uncached(conn,sources), _set_bytes))

    def _denied_uncached(self, conn, sources=None):
        rows=sources() if sources else self._source_access(conn)
        # Immutable: the request-local cache shares this value across callers.
        return frozenset(_reaching((key for key,withdrawn,roles,_ in rows if withdrawn or self.role not in roles),
                                   [(key,refs) for key,_,_,refs in rows]))

    def _denied_among(self, conn, ids):
        """A set that agrees with _denied on every one of ids; its other members mean nothing. A write asks about the
        few sources it touches, so this follows only their citations. Always read afresh, never remembered; a read
        request, whose snapshot cannot change, uses its own _denied. The queries must see one state, so call it under
        _one_view, the workspace row lock, or a file cache fenced by the permission epoch."""
        ids = set(ids)
        if not ids:
            return frozenset()
        if read_session.CURRENT.get() is not None:
            return self._denied(conn)
        base, edges, seen, wanted = set(), [], set(ids), ids
        for _ in range(LOOKUP_ROUNDS):
            if len(seen) > LOOKUP_IDS:
                break
            cited = set()
            for key,withdrawn,roles,metadata in conn.execute(
                    'SELECT source_id,withdrawn,allowed_roles,metadata FROM gizmo_pg_sources '
                    'WHERE workspace=%s AND source_id=ANY(%s)', (self.workspace,sorted(wanted))).fetchall():
                if withdrawn or self.role not in roles:
                    base.add(key)
                edges.append((key,_refs(metadata)))
                cited |= edges[-1][1]
            wanted = cited - seen
            if not wanted:
                return frozenset(_reaching(base,edges))
            seen |= wanted
        return self._denied(conn)

    def restricted_ids(self):
        """What this role may not read whatever its withdrawal (see _restricted_uncached). Readers outside the
        store use it before they reveal anything about a record, including its ID."""
        with self._connect() as conn:
            return self._restricted(conn)

    def _restricted(self, conn, sources=None):
        return read_session.memo('restricted', (str(self.root),self.workspace,self.role),
                                 lambda: self._reused('restricted', lambda: self._restricted_uncached(conn,sources), _set_bytes))

    def _restricted_uncached(self, conn, sources=None):
        """Sources this role may not read whatever their withdrawal, and what references them. A source the role
        could never read stays restricted after it is withdrawn: withdrawal never widens what a role sees. It
        may share _denied's rows, never its answer."""
        rows=sources() if sources else self._source_access(conn)
        return frozenset(_reaching((key for key,_,roles,_ in rows if self.role not in (roles or ())),
                                   [(key,refs) for key,_,_,refs in rows]))

    @staticmethod
    def _withheld(raw, filtered, restricted, edges=None):
        """Derived Core records (withdrawn_support.DERIVED) the reader's view left out: their identity and
        citations, never their content, so readers can list them as affected. withdrawn_support.reader_view lists
        only those whose support a withdrawal reached. A record that also rests on a source this role may not read
        stays out entirely. raw is the state before _filter; edges is _edges(raw) when the caller has it."""
        if all(len(raw.get(c) or {}) == len(filtered.get(c) or {}) for c in withdrawn_support.DERIVED):
            return {}
        # The same dependency walk and fixed point as the reader's view, over every collection, seeded with what
        # this role may not read: anything that reaches a restricted source, by any edge, stays out entirely.
        # Two collections can hold one ID (withdrawn_support._records): it rests on what each of them cites.
        blocked = _reaching(restricted, [(key, found) for (_, key), found in
                                         (_edges(raw) if edges is None else edges).items()])
        held = {}
        for collection in withdrawn_support.DERIVED:
            for key, row in (raw.get(collection) or {}).items():
                if key not in (filtered.get(collection) or {}) and key not in blocked:
                    withdrawn_support.hold(held, collection, key, row)
        return held

    def _path_bindings(self, conn, paths=None):
        """_path_bindings_uncached for every path or, outside a read request, for just the few given."""
        if paths is not None and read_session.CURRENT.get() is None and len(paths) <= LOOKUP_IDS:
            return self._path_bindings_uncached(conn,sorted(paths)) if paths else {}
        return read_session.memo('path_bindings', (str(self.root),self.workspace),
                                 lambda: self._reused('path_bindings', lambda: self._path_bindings_uncached(conn), _bindings_bytes))

    def _path_bindings_uncached(self, conn, paths=None):
        """Every source identity ever bound to each retained path.

        A source can move; bytes written at its earlier path remain in file
        history. The current source row records only the latest path, so the
        historical bindings come from authoritative Core record versions. Any
        denied binding denies the path at every revision (fail closed).
        """
        only = ('','') if paths is None else (' AND path=ANY(%s)'," AND payload->>'path'=ANY(%s)")
        given = () if paths is None else (paths,)
        rows = conn.execute(
            "SELECT path,source_id FROM gizmo_pg_sources WHERE workspace=%s AND path IS NOT NULL" + only[0] + " "
            "UNION SELECT payload->>'path',record_id FROM gizmo_pg_record_versions WHERE workspace=%s AND scope='core' "
            "AND collection IN ('inputs','source_registry','withdrawn_inputs','withdrawn_records') "
            "AND jsonb_typeof(payload->'path')='string'" + only[1], (self.workspace,*given,self.workspace,*given)).fetchall()
        bindings = {}
        for path,source_id in rows:
            bindings.setdefault(path,[]).append(source_id)
        return {path:sorted(ids) for path,ids in bindings.items()}

    def _path_allowed(self, conn, path, denied=None, bindings=None):
        bindings = self._path_bindings(conn,{path}) if bindings is None else bindings
        denied = self._denied_among(conn,bindings.get(path,())) if denied is None else denied
        return not any(source_id in denied for source_id in bindings.get(path,()))

    def _filter(self, state, denied, edges=None):
        """The state without anything that reaches a denied ID. The state passed in keeps every collection and
        record (_withheld compares against it), and the result shares its rows. Only _visible calls this, with a
        state nothing else holds."""
        if not denied:
            # Nothing is withdrawn or role-restricted, so every payload is returned unchanged.
            return state
        # Walk each payload once; the fixed point, the final filter and _withheld reuse it.
        edges=_edges(state) if edges is None else edges
        # Historical domain/reconciliation data can reference a candidate or job
        # rather than sources directly. Follow those typed identity edges before
        # deciding which retained payloads may be returned.
        denied=_reaching(denied,[(key,found) for (_,key),found in edges.items()])
        result=copy.copy(state)
        for collection,value in state.items():
            if collection.startswith('withdrawn_'):continue
            if collection in COLLECTIONS and isinstance(value,dict):
                result[collection]={key:row for key,row in value.items() if key not in denied and edges[(collection,key)].isdisjoint(denied)}
            elif isinstance(value,list):
                result[collection]=[row for row in value if _dependencies(row).isdisjoint(denied)]
            elif not _dependencies(value).isdisjoint(denied):
                del result[collection]
        return result

    def _visible(self, conn, rows, *, stubs=False, hidden=None):
        """(the state this role may see, stubs of the derived records left out) from rows just fetched. It takes
        rows, never a state: the result shares its records with the unfiltered state, so that one is built here
        and dropped here, and no caller can pass one that is kept or used elsewhere. hidden, a set, gets every ID
        that made _filter leave something out."""
        raw = self._inflate(rows)
        sources = functools.cache(lambda: self._source_access(conn))  # for this call only, and only if asked
        denied = self._denied(conn, sources)
        edges = _edges(raw) if denied else None
        if denied:
            denied = frozenset(_reaching(denied,[(key,found) for (_,key),found in edges.items()]))
            if hidden is not None:
                hidden |= denied
        state = self._filter(raw, denied, edges)
        return state, self._withheld(raw, state, self._restricted(conn, sources), edges) if stubs else {}

    @staticmethod
    def _flatten(state):
        rows = {}
        for collection, value in state.items():
            if collection in COLLECTIONS:
                if not isinstance(value, dict) or any(not isinstance(v,dict) for v in value.values()):
                    raise ValueError('Operational collections require keyed object records.')
                rows[('__fields__',collection)] = {'collection':True}
                for key, payload in value.items():
                    if not isinstance(key,str) or not key:
                        raise ValueError('Record identities must be nonempty strings.')
                    rows[(collection,key)] = payload
            else:
                rows[('__fields__',collection)] = {'value':value}
        return rows

    @staticmethod
    def _inflate(rows):
        result = {}
        for collection,key,payload in rows:
            if collection == '__fields__':
                if payload.get('collection') is True:
                    result.setdefault(key,{})
                else:
                    result[key] = payload['value']
            else:
                result.setdefault(collection,{})[key] = payload
        return result

    def _load(self):
        session = read_session.CURRENT.get()
        if session is not None:
            session.guard(self)
        return read_session.memo('state', (str(self.root), self.workspace, self.scope, self.role), self._load_reused)

    def _load_reused(self):
        if not self._reuses():
            return self._load_uncached()
        loaded = self._reused('state', self._load_uncached, _state_bytes, scope=self.scope)
        # Requests share the rows. Everything else on a snapshot (its store, edits, fetched files) is this request's own.
        # Only a finished load is kept: _filter shares rows with the state it is given, so it never gets a kept one,
        # and historical states, filtered with current denials, are not kept at all.
        revision,_,kept,receipts = loaded
        def shell(snapshot):
            own = PostgresSnapshot(self, revision, snapshot, snapshot.seq)
            own.withheld_records = snapshot.withheld_records
            return own
        state = shell(kept)
        if self.scope == 'core':
            withdrawn_support.share(kept, state, shell)
        return revision,revision,state,receipts

    @staticmethod
    def _reuses():
        session = read_session.CURRENT.get()
        return session is not None and session.reuse and snapshot_cache.CACHE.enabled()

    def _reused(self, kind, load, size, scope=None):
        """load()'s value, or the equal one this process kept from an earlier read of the same database snapshot
        (snapshot_cache). Only inside a read request; a write always loads its own. Callers must not change it."""
        if not self._reuses():
            return load()
        identity,generation = read_session.memo('snapshot_identity', (self.dsn,self.workspace), self._request_identity)
        if identity is None:
            return load()
        slot = (kind,scope,self.role)
        found = snapshot_cache.CACHE.get(identity, slot)
        if kind == 'state':
            request_metrics.count('snapshot_cache_hits' if found else 'snapshot_cache_misses')
        if found:
            return found[0]
        value = load()
        if not snapshot_cache.CACHE.put(identity, slot, value, size(value), generation, self._still_published(identity)):
            request_metrics.count('snapshot_cache_skips')
        return value

    def _request_identity(self):
        """_snapshot_identity, after bringing what is kept from an earlier snapshot up to it when only plain additions
        and changes were published since (snapshot_changes). Otherwise the cache drops it on the next get."""
        identity,generation = self._snapshot_identity()
        held = (snapshot_cache.CACHE.held(identity,generation)
                if identity is not None and snapshot_cache.advances() else None)
        if held is not None:
            old,kept = held
            with self._connect() as conn:
                changes = snapshot_changes.between(conn,self.workspace,old,identity,COLLECTIONS)
            advanced = changes.apply(kept,_rows_bytes) if changes is not None else None
            if advanced is not None and snapshot_cache.CACHE.advance(
                    old,identity,advanced,generation,self._still_published(identity)):
                request_metrics.count('snapshot_cache_advances')
        return identity,generation

    def _snapshot_identity(self):
        """(what identifies the database snapshot this request reads, the cache's generation when it opened), read in
        the request's own transaction. None instead of an identity when the workspace isn't one this runtime can load.

        Every publication and purge moves seq and its own scope's revision, a new random one. All three scopes count:
        a Core withdrawal changes what the Work scope may show, and a purge rewrites every scope while only Core's
        revision moves. The database's OID tells a recreated database from the one it replaced.

        Hand-written SQL may move no revision, so the row versions of every table the kept values come from count too:
        a rewritten row gets a newer xmin and a deleted one lowers the count. Reading them takes a scan, which is skipped
        when an earlier one ran at the same moment: PostgreSQL's own snapshot (which transactions had completed) is
        equal, and any committed write anywhere in the server would have changed it."""
        with self._connect() as conn:
            generation = conn.cache_generation
            database,versions,seq,revisions,started,visible = conn.execute(
                'SELECT (SELECT oid::text FROM pg_database WHERE datname=current_database()),'
                '(SELECT array_agg(version) FROM gizmo_pg_schema),'
                '(SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%(workspace)s),'
                "(SELECT array_agg(scope||'='||revision ORDER BY scope) FROM gizmo_pg_scopes WHERE workspace=%(workspace)s),"
                'pg_postmaster_start_time()::text,pg_current_snapshot()::text', {'workspace':self.workspace}).fetchone()
            if versions != [1] or seq is None or len(revisions or ()) != len(SCOPES):
                return None,generation  # The load itself says what is wrong.
            published = (self.dsn,self.workspace,database,seq,tuple(revisions))
            moment = (published,started,visible)
            rows = snapshot_cache.CACHE.scanned(moment)
            if rows is None:
                rows = self._row_versions(conn)
                snapshot_cache.CACHE.scan(moment, rows)
        return (*published,rows),generation

    def _row_versions(self, conn):
        """A count and a sum of xmin for each table the loaded state, access sets and path bindings are read from.
        Of the record versions, only those _path_bindings reads."""
        request_metrics.count('snapshot_cache_scans')
        counted = 'SELECT count(*)||\':\'||coalesce(sum(xmin::text::bigint),0) FROM gizmo_pg_'
        return conn.execute(
            f'SELECT ({counted}sources WHERE workspace=%(workspace)s),({counted}records WHERE workspace=%(workspace)s),'
            f'({counted}receipts WHERE workspace=%(workspace)s),'
            f"({counted}record_versions WHERE workspace=%(workspace)s AND scope='core' "
            "AND collection IN ('inputs','source_registry','withdrawn_inputs','withdrawn_records'))",
            {'workspace':self.workspace}).fetchone()

    def _still_published(self, identity):
        """Asks, on a short connection of its own, whether nothing was published or purged since identity was read or,
        when the next read could advance (snapshot_changes), nothing but publications that removed no record."""
        dsn,workspace,_,seq,revisions,_ = identity
        def still():
            import psycopg
            with psycopg.connect(dsn, connect_timeout=5, autocommit=True) as conn:
                conn.execute("SELECT set_config('gizmo.workspace',%s,false),set_config('statement_timeout','2000',false)",
                             (workspace,))
                now,current,known,plain = conn.execute(
                    "SELECT w.seq,(SELECT array_agg(scope||'='||revision ORDER BY scope) FROM gizmo_pg_scopes WHERE workspace=w.workspace),"
                    '(SELECT count(*) FROM gizmo_pg_revisions WHERE workspace=w.workspace AND revision=ANY(%s)),'
                    "(SELECT count(*) FROM gizmo_pg_events WHERE workspace=w.workspace AND seq>%s AND kind='publication' "
                    "AND metadata->>'removed_records'='0') FROM gizmo_pg_workspaces w WHERE w.workspace=%s",
                    ([revision.split('=',1)[1] for revision in revisions],seq,workspace)).fetchone()
                if (now,current) == (seq,list(revisions)):
                    return True
                return snapshot_cache.advances() and now > seq and known == len(revisions) and plain == now-seq
        return still

    @request_metrics.measured('snapshot', 'state_loads')
    def _load_uncached(self):
        with self._connect() as conn:
            # Revisions and rows are pinned within one repeatable read snapshot.
            # SET TRANSACTION must precede queries, so a single joined statement
            # below carries the record revision; CAS/fence catches concurrent commits.
            if conn.execute('SELECT version FROM gizmo_pg_schema').fetchall()!=[(1,)]:
                raise Conflict('Unsupported PostgreSQL operational schema; install a compatible runtime.')
            before = conn.execute('SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s', (self.workspace,)).fetchone()
            row = conn.execute('SELECT s.revision,r.seq FROM gizmo_pg_scopes s JOIN gizmo_pg_revisions r '
                               'ON r.workspace=s.workspace AND r.revision=s.revision WHERE s.workspace=%s AND s.scope=%s',
                               (self.workspace,self.scope)).fetchone()
            if row is None:
                raise ValueError('PostgreSQL workspace scope is not initialized.')
            revision,seq = row
            rows = conn.execute('SELECT collection,record_id,payload FROM gizmo_pg_records WHERE workspace=%s AND scope=%s',
                                (self.workspace,self.scope)).fetchall()
            # Evolution validators need unavailable binding identities to emit
            # gaps and withhold dependent contracts, rather than silently losing
            # the candidate which supplies the authorization dependency. Public
            # Evolution reads revalidate every binding against current Core.
            hidden = set()
            state, withheld = ((self._inflate(rows), {}) if self.scope == 'evolution' else
                               self._visible(conn, rows, stubs=True, hidden=hidden))
            receipt_rows = conn.execute('SELECT operation_id,fingerprint,revision,parent,result,withdrawn_by FROM gizmo_pg_receipts '
                                       'WHERE workspace=%s AND scope=%s', (self.workspace,self.scope)).fetchall()
            receipts = {key:{'fingerprint':fp,'revision':rev,'parent':parent,'result':result,
                             **({'withdrawn_by':withdrawn} if withdrawn else {})}
                        for key,fp,rev,parent,result,withdrawn in receipt_rows}
            after = conn.execute('SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s', (self.workspace,)).fetchone()
            if before != after:
                raise _raced('Workspace changed while loading; retry.')
        if self.scope == 'evolution' and (type(state.get('evolution_format',1)) is not int or state.get('evolution_format',1) not in range(1,6)):
            raise Conflict('Unsupported evolution workspace format.')
        snapshot = PostgresSnapshot(self,revision,state,seq)
        # Never a state key: it is not a collection and must never be written back.
        snapshot.withheld_records = withheld
        snapshot.hidden = frozenset(hidden)
        return revision, revision, snapshot, receipts

    @staticmethod
    def _input_terms_entry(state, row):
        """(fingerprint, heading terms, body terms) for one input, or None if its body cannot be verified."""
        try:
            raw = state.read_bytes(row['path'])
            _, delimiter, body = raw.partition(b'\n---\n')
            if not delimiter or hashlib.sha256(body).hexdigest() != row['content_sha256']:
                return None
            heading,words = search_terms.input_terms(row, body.decode('utf-8'))
            return search_terms.input_fingerprint(row), sorted(heading), sorted(words)
        except (KeyError, TypeError, ValueError, OSError, PermissionError):
            # An unindexed input makes search fall back to the full scan; never guess terms.
            return None

    def _input_terms_ready(self, conn):
        """Whether the optional index table exists. Databases created before it keep working without it."""
        if getattr(self, '_input_terms_table', False):
            return True
        ready = conn.execute("SELECT to_regclass('gizmo_pg_input_terms')").fetchone()[0] is not None
        if ready:
            self._input_terms_table = True
        return ready

    def _sync_input_terms(self, conn, state, changes, removed):
        """Keep the derived term index in the publishing transaction for every changed input."""
        if not self._input_terms_ready(conn):
            return
        for collection,key in removed:
            if collection == 'inputs':
                conn.execute('DELETE FROM gizmo_pg_input_terms WHERE workspace=%s AND source_id=%s', (self.workspace,key))
        for (collection,key),row in changes.items():
            if collection != 'inputs':
                continue
            entry = self._input_terms_entry(state,row) if isinstance(row,dict) else None
            if entry is None:
                conn.execute('DELETE FROM gizmo_pg_input_terms WHERE workspace=%s AND source_id=%s', (self.workspace,key))
                continue
            conn.execute('INSERT INTO gizmo_pg_input_terms(workspace,source_id,fingerprint,heading_terms,body_terms) '
                         'VALUES (%s,%s,%s,%s,%s) ON CONFLICT(workspace,source_id) DO UPDATE SET fingerprint=EXCLUDED.fingerprint,'
                         'heading_terms=EXCLUDED.heading_terms,body_terms=EXCLUDED.body_terms',
                         (self.workspace,key,*entry))

    def reindex_inputs(self):
        """Rebuild the derived input term index from current state. Operator maintenance; no revision change."""
        if self.scope != 'core' or self.role != 'operator':
            raise PermissionError('Reindexing requires the operator profile on the core scope.')
        if read_session.CURRENT.get() is not None:
            raise PermissionError('Cannot publish from a read-only request scope.')
        revision,_,state,_ = self._load_uncached()
        state.paths()  # one bulk file load instead of a query per input
        entries = {key:self._input_terms_entry(state,row) for key,row in state.get('inputs',{}).items()}
        with self._connect() as conn:
            if not self._input_terms_ready(conn):
                raise Conflict('The search index table is missing; run the reindex-search admin command.')
            conn.execute('SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s FOR UPDATE', (self.workspace,))
            current = conn.execute('SELECT revision FROM gizmo_pg_scopes WHERE workspace=%s AND scope=%s',
                                   (self.workspace,self.scope)).fetchone()[0]
            if current != revision:
                raise Conflict('Workspace changed while indexing; retry.')
            conn.execute('DELETE FROM gizmo_pg_input_terms WHERE workspace=%s', (self.workspace,))
            for key,entry in sorted(entries.items()):
                if entry is not None:
                    conn.execute('INSERT INTO gizmo_pg_input_terms(workspace,source_id,fingerprint,heading_terms,body_terms) '
                                 'VALUES (%s,%s,%s,%s,%s)', (self.workspace,key,*entry))
        return {'revision':revision,'inputs':len(entries),'indexed':sum(e is not None for e in entries.values()),
                'unindexed':sorted(key for key,e in entries.items() if e is None)}

    @request_metrics.measured('input_index')
    def input_candidates(self, inputs, topic):
        """Topic hits per matching input, or None when the index does not cover exactly these inputs.

        Returns {source_id: (topic terms in its heading, topic terms in its body)} for
        every input sharing at least one topic term, which is exactly the set a full
        scan scores above zero. One statement checks coverage (every given input
        indexed at its current fingerprint) and selects hits, so both see one snapshot.
        """
        if self.scope != 'core':
            return None
        fingerprints = {key:search_terms.input_fingerprint(row) for key,row in inputs.items()}
        ids = sorted(fingerprints)
        topic = sorted(topic)
        with self._connect() as conn:
            if not self._input_terms_ready(conn):
                request_metrics.count('input_index_misses')
                return None
            count,digest,hits = conn.execute(
                'WITH scoped AS (SELECT source_id,fingerprint,heading_terms,body_terms FROM gizmo_pg_input_terms '
                '  WHERE workspace=%(workspace)s AND source_id = ANY(%(ids)s::text[])) '
                'SELECT (SELECT count(*) FROM scoped), '
                '(SELECT md5(coalesce(string_agg(source_id||\':\'||fingerprint, \',\' ORDER BY source_id COLLATE "C"), \'\')) FROM scoped), '
                '(SELECT coalesce(json_agg(json_build_array(source_id,'
                '   ARRAY(SELECT unnest(heading_terms) INTERSECT SELECT unnest(%(topic)s::text[])),'
                '   ARRAY(SELECT unnest(body_terms) INTERSECT SELECT unnest(%(topic)s::text[])))), \'[]\'::json) '
                ' FROM scoped WHERE heading_terms && %(topic)s::text[] OR body_terms && %(topic)s::text[])',
                {'workspace':self.workspace,'ids':ids,'topic':topic}).fetchone()
        if count != len(ids) or digest != search_terms.coverage_digest(fingerprints):
            request_metrics.count('input_index_misses')
            return None
        request_metrics.count('input_index_hits')
        hits = json.loads(hits) if isinstance(hits,str) else hits
        return {source_id:(set(heading),set(body)) for source_id,heading,body in hits}

    def read(self):
        request_metrics.count('state_reads')
        revision,_,state,_ = self._load()
        current = request_metrics.CURRENT.get()
        if current is not None:
            current.revisions[self.ref] = revision
        return revision,state

    def historical_state(self, revision):
        with self._connect() as conn:
            row = conn.execute('SELECT seq FROM gizmo_pg_revisions WHERE workspace=%s AND scope=%s AND revision=%s',
                               (self.workspace,self.scope,revision)).fetchone()
            if row is None:
                raise ValueError('Revision is outside this workspace scope.')
            rows = conn.execute('SELECT collection,record_id,payload FROM (SELECT DISTINCT ON(collection,record_id) '
                                'collection,record_id,payload FROM gizmo_pg_record_versions WHERE workspace=%s AND scope=%s '
                                'AND seq<=%s ORDER BY collection,record_id,seq DESC) history WHERE payload IS NOT NULL',
                                (self.workspace,self.scope,row[0])).fetchall()
            return PostgresSnapshot(self,revision,self._visible(conn, rows)[0],row[0])

    def changed_paths(self, older, newer):
        """Files published after one revision of this scope and up to another."""
        with self._connect() as conn:
            seqs = dict(conn.execute('SELECT revision,seq FROM gizmo_pg_revisions WHERE workspace=%s AND scope=%s '
                                     'AND revision=ANY(%s)', (self.workspace,self.scope,[older,newer])).fetchall())
            return {path for path, in conn.execute('SELECT DISTINCT path FROM gizmo_pg_files WHERE workspace=%s AND seq>%s '
                                                   'AND seq<=%s', (self.workspace,seqs[older],seqs[newer])).fetchall()}

    def _ancestor(self, older, newer, check=None):
        return read_session.memo('ancestry',(str(self.root),self.workspace,self.scope,older,newer),
                                 check or (lambda:self._ancestor_uncached(older,newer)))

    def _ancestor_uncached(self, older, newer):
        with self._connect() as conn:
            rows = dict(conn.execute('SELECT revision,seq FROM gizmo_pg_revisions WHERE workspace=%s AND scope=%s '
                                     'AND revision=ANY(%s)', (self.workspace,self.scope,[older,newer])).fetchall())
            return older in rows and newer in rows and rows[older] <= rows[newer]

    def _file(self, path, revision):
        return read_session.memo('blob',(str(self.root),self.workspace,self.role,revision,path),lambda:self._file_uncached(path,revision))

    def _seqs_within(self, conn, revisions, newest):
        """{revision: seq} for newest and those of the revisions in its history. Answers _ancestor for each too."""
        seqs = dict(conn.execute('SELECT revision,seq FROM gizmo_pg_revisions WHERE workspace=%s AND scope=%s '
                                 'AND revision=ANY(%s)', (self.workspace,self.scope,sorted({newest,*revisions}))).fetchall())
        return {rev:seqs[rev] for rev in {newest,*revisions}
                if self._ancestor(rev,newest,lambda rev=rev:rev in seqs and newest in seqs and seqs[rev]<=seqs[newest])}

    def _records_at(self, collection, wanted, newest):
        """{(ID, revision): payload} for the wanted records that historical_state(revision)[collection] would show.

        It hides a record that reaches a denied ID through any record as of that revision, so this follows what
        each wanted record cites, and what that cites, instead of loading every record of the workspace."""
        collections = [name for name in COLLECTIONS if not name.startswith('withdrawn_')]
        with self._connect() as conn:
            seqs = self._seqs_within(conn,{rev for _,rev in wanted},newest)
            denied = self._denied(conn)
            found,cites = {},{}
            reached = {(key,seqs[rev]) for key,rev in wanted if rev in seqs}
            while reached:
                cites.update({node:set() for node in reached})
                rows = conn.execute(
                    'SELECT w.id,w.seq,v.collection,v.payload FROM unnest(%s::text[],%s::bigint[]) AS w(id,seq) '
                    'CROSS JOIN unnest(%s::text[]) AS c(name) CROSS JOIN LATERAL (SELECT collection,payload '
                    '  FROM gizmo_pg_record_versions WHERE workspace=%s AND scope=%s AND collection=c.name AND record_id=w.id '
                    '  AND seq<=w.seq ORDER BY seq DESC LIMIT 1) v WHERE v.payload IS NOT NULL',
                    ([key for key,_ in reached],[seq for _,seq in reached],collections,self.workspace,self.scope)).fetchall()
                for key,seq,name,payload in rows:
                    cites[key,seq] |= {(ref,seq) for ref in _dependencies(payload)}
                    if name == collection:
                        found[key,seq] = payload
                # With nothing denied, nothing is hidden and what the records cite doesn't matter.
                reached = {ref for node in reached for ref in cites[node]} - cites.keys() if denied else ()
        hidden = {node for node in cites if node[0] in denied}
        while following := {node for node,refs in cites.items() if node not in hidden and refs & hidden}:
            hidden |= following
        return {(key,rev):found[key,seqs[rev]] for key,rev in wanted
                if rev in seqs and (key,seqs[rev]) in found and (key,seqs[rev]) not in hidden}

    def _files_at(self, wanted, newest):
        """{(path, revision): (file revision, bytes)} for the wanted pairs, and for each path at newest too, with
        the same authorization, history and integrity checks as _file. Pairs that fail one are left out."""
        with self._connect() as conn:
            seqs = self._seqs_within(conn,{rev for _,rev in wanted},newest)
            denied,bindings = self._denied(conn),self._path_bindings(conn)
            pairs = sorted({pair for path,rev in wanted if rev in seqs and self._path_allowed(conn,path,denied,bindings)
                            for pair in ((path,rev),(path,newest))})
            # A path usually has the same bytes at both revisions; each stored file is sent once.
            rows = conn.execute(
                'SELECT f.path,array_agg(w.revision),f.revision,f.content,f.sha256 '
                'FROM unnest(%s::text[],%s::text[],%s::bigint[]) AS w(path,revision,seq) '
                'JOIN gizmo_pg_files f ON f.workspace=%s AND f.path=w.path AND f.seq=(SELECT max(seq) FROM gizmo_pg_files '
                '  WHERE workspace=%s AND path=w.path AND seq<=w.seq) '
                'WHERE f.content IS NOT NULL GROUP BY f.workspace,f.path,f.seq',
                ([path for path,_ in pairs],[rev for _,rev in pairs],[seqs[rev] for _,rev in pairs],
                 self.workspace,self.workspace)).fetchall() if pairs else []
        found = {}
        for path,revisions,file_revision,content,digest in rows:
            raw = bytes(content)
            if hashlib.sha256(raw).hexdigest() == digest:
                found.update({(path,rev):(file_revision,raw) for rev in revisions})
        return found

    def knows_revision(self, revision):
        """False when revision can be shown not to be in this workspace's history (PostgreSQL keeps every
        revision it published, in every scope): a Git commit ID, or a pg: revision this workspace never
        published. True when it published it. None when it can't tell, so callers keep their usual message."""
        if not isinstance(revision, str):
            return None
        if re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', revision):
            return False
        if not re.fullmatch(r'pg:[0-9a-f]{32}', revision):
            return None
        try:
            with self._connect() as conn:
                row = conn.execute('SELECT 1 FROM gizmo_pg_revisions WHERE workspace=%s AND revision=%s',
                                   (self.workspace, revision)).fetchone()
        except Exception:
            return None
        return row is not None

    def _file_uncached(self, path, revision):
        with self._one_view() as conn:
            if not self._path_allowed(conn,path):
                raise PermissionError('Source is withdrawn or unavailable to this connection role.')
            row = conn.execute('SELECT seq FROM gizmo_pg_revisions WHERE workspace=%s AND revision=%s',
                               (self.workspace,revision)).fetchone()
            if row is None:
                raise ValueError('Revision is outside this workspace.')
            file = conn.execute('SELECT revision,content,sha256 FROM gizmo_pg_files WHERE workspace=%s AND path=%s '
                                'AND seq<=%s ORDER BY seq DESC LIMIT 1', (self.workspace,path,row[0])).fetchone()
            if file is None or file[1] is None:
                raise FileNotFoundError(path)
            raw = bytes(file[1])
            if hashlib.sha256(raw).hexdigest() != file[2]:
                raise ValueError('Historical source failed its integrity check.')
            return file[0],raw

    def _receipt(self, key, record, receipts):
        revision = record['revision']
        if record.get('withdrawn_by'):
            withdrawal = receipts.get(record['withdrawn_by'])
            if withdrawal:
                revision = withdrawal['revision']
        cited = () if record.get('withdrawn_by') else _refs(record['result'])
        with self._one_view() as conn:
            hidden = not self._denied_among(conn,cited).isdisjoint(cited)
            # Redaction also drops IDs that _refs does not count as citations, so it needs the whole set.
            denied = self._denied(conn) if hidden else ()
            if record.get('withdrawn_by') and not receipts.get(record['withdrawn_by']):
                latest=conn.execute('SELECT revision FROM gizmo_pg_receipts WHERE workspace=%s AND scope=%s AND operation_id=%s',
                                    (self.workspace,self.scope,record['withdrawn_by'])).fetchone()
                if latest:revision=latest[0]
        result = copy.deepcopy(record['result'])
        if hidden:
            result = _redact(result,denied)
        return {'operation_id':key, 'revision':revision, 'result':result}

    def receipt(self, operation_id):
        if read_session.CURRENT.get() is not None:
            _,_,_,receipts = self._load()  # this request's own copy, already loaded for most reads
            record = receipts.get(operation_id)
        elif not isinstance(operation_id,str) or '\0' in operation_id:
            return None  # No stored ID is either, and PostgreSQL would refuse the comparison.
        else:
            # One row, not the whole workspace: a write asks for its input's receipt while it validates.
            with self._connect() as conn:
                row = conn.execute('SELECT fingerprint,revision,parent,result,withdrawn_by FROM gizmo_pg_receipts '
                                   'WHERE workspace=%s AND scope=%s AND operation_id=%s',
                                   (self.workspace,self.scope,operation_id)).fetchone()
            record = dict(zip(('fingerprint','revision','parent','result','withdrawn_by'),row)) if row else None
            receipts = {}  # _receipt reads the withdrawal's own row when there is one.
        return self._receipt(operation_id,record,receipts) if record else None

    def _verify_identity_outbox(self,conn,work_id,expected,operation_id,payload):
        from evolution_identity import _digest
        row=conn.execute("SELECT payload FROM gizmo_pg_records WHERE workspace=%s AND scope='evolution' AND collection='jobs' AND record_id=%s",(self.workspace,work_id)).fetchone()
        job=row[0] if row else {}
        outbox=job.get('identity_outbox')
        if (job.get('type')!='identity-reconcile' or job.get('status') not in ('awaiting_apply','complete')
                or outbox!=expected or not isinstance(outbox,dict)
                or outbox.get('digest')!=_digest(outbox.get('judgements'))
                or operation_id!=outbox.get('operation_id')
                or operation_id!='evolution-identity-'+_digest([work_id,outbox.get('judge'),outbox.get('judgements')])[:32]
                or payload!={'tool':'record_identity_judgements','judge':outbox.get('judge'),'judgements':outbox.get('judgements')}):
            raise PermissionError('Core identity effect requires the exact durable accepted outbox.')

    def apply_identity_outbox(self,work_id,expected_outbox):
        """Server-only narrow effect; never grants general Core write authority."""
        if self.scope!='evolution' or self.role not in ('operator','proposer'):
            raise PermissionError('Identity outbox application requires a proposer or operator Evolution connection.')
        import entity_domain
        core=self.sibling('core')
        outbox=copy.deepcopy(expected_outbox)
        if not isinstance(outbox,dict) or not {'operation_id','judge','judgements','digest'}<=outbox.keys():
            raise ValueError('A durable identity outbox is required.')
        operation_id=outbox['operation_id']
        payload={'tool':'record_identity_judgements','judge':outbox['judge'],'judgements':outbox['judgements']}
        with core._connect() as conn:
            core._verify_identity_outbox(conn,work_id,outbox,operation_id,payload)
        revision=core.read()[0]
        return core.transact(operation_id,payload,revision,
            lambda state,rev:entity_domain.record_judgements(state,operation_id,outbox['judge'],outbox['judgements'],rev),
            _identity_guard=(work_id,outbox))

    def writer_of(self, operation_id):
        """The writer stored with an operation's publication event in this scope, or None (unknown
        operation, or saved before writers were recorded). Provenance only: never an input to a
        permission or approval decision."""
        with self._connect() as conn:
            row = conn.execute("SELECT metadata->'writer' FROM gizmo_pg_events WHERE workspace=%s AND scope=%s "
                               "AND operation_id=%s AND kind='publication'",
                               (self.workspace,self.scope,operation_id)).fetchone()
        return dict(row[0]) if row and isinstance(row[0],dict) else None

    def writers(self, since=None):
        """Every stored writer in this scope recorded at or after since, one per operation, for counts."""
        with self._connect() as conn:
            rows = conn.execute("SELECT metadata->'writer' FROM gizmo_pg_events WHERE workspace=%s AND scope=%s "
                                "AND kind='publication' AND metadata ? 'writer'",
                                (self.workspace,self.scope)).fetchall()
        return [dict(value) for value, in rows if since_filter(value,since)]

    @counted
    def transact(self, operation_id, payload, expected_revision, apply, *, _identity_guard=None):
        # One writer per write, read before any attempt: a write re-run on fresh state keeps it.
        token = provenance.WRITE.set(provenance.writer())
        try:
            return self._transact(operation_id, payload, expected_revision, apply, _identity_guard=_identity_guard)
        finally:
            provenance.WRITE.reset(token)

    def _transact(self, operation_id, payload, expected_revision, apply, *, _identity_guard=None):
        if read_session.CURRENT.get() is not None:
            raise PermissionError('Cannot publish from a read-only request scope.')
        if self.role == 'reader' or (self.scope == 'core' and self.role != 'operator' and not (self.role=='proposer' and _identity_guard is not None)):
            raise PermissionError('Connection role cannot mutate this state scope.')
        if not isinstance(operation_id,str) or not operation_id.strip():
            raise ValueError('A stable operation ID is required.')
        if _identity_guard is not None:
            if self.scope!='core' or self.role not in ('operator','proposer') or payload.get('tool')!='record_identity_judgements':
                raise PermissionError('Invalid accepted identity effect capability.')
            import entity_domain
            # Even an internal caller supplying the private guard cannot supply
            # arbitrary mutation code: the accepted effect has one server callback.
            apply=lambda state,rev:entity_domain.record_judgements(state,operation_id,payload['judge'],payload['judgements'],rev)
        fingerprint = hashlib.sha256(_encode(payload)).hexdigest()
        # A stale expected_revision is refused unless the operation is listed in
        # PER_RECORD_OPERATIONS, which conflict only with what they change. When another
        # publication in this scope commits between this write's load and its commit,
        # the write is loaded and validated again on fresh state (a strict write whose
        # revision is then stale is refused there): its domain checks read what is current. A write pinned to other scopes' revisions (source_guards:
        # Evolution pins Core evidence for one validation) is not re-run; it still
        # reports the race. Loading again is always safe: nothing has run yet.
        rerun = not self.source_guards
        for attempt in range(WRITE_ATTEMPTS):
            progress = {'applied': False}
            try:
                return self._transact_once(operation_id, payload, expected_revision, apply, fingerprint,
                                           _identity_guard, progress)
            except Conflict as error:
                if not getattr(error, 'retry_on_fresh_state', False):
                    raise
                if attempt == WRITE_ATTEMPTS - 1 or (progress['applied'] and not rerun):
                    raise write_conflict(str(error)) from None
                request_metrics.count('write_retries')
                time.sleep(random.uniform(0, min(0.25, 0.005 * 2 ** attempt)))  # Jittered backoff spreads contenders.

    def _transact_once(self, operation_id, payload, expected_revision, apply, fingerprint, _identity_guard, progress):
        base,_,state,receipts = self._load_uncached()
        previous = receipts.get(operation_id)
        if previous:
            if previous['fingerprint'] != fingerprint:
                raise Conflict('Operation ID already used for a different request.')
            return self._receipt(operation_id,previous,receipts)
        per_record = self._per_record(payload)
        if expected_revision is not None and expected_revision != base and not per_record:
            raise write_conflict('Workspace revision changed.')
        old = _independent(self._flatten(state))
        reads = set()
        if expected_revision is not None and expected_revision != base:
            reads = PER_RECORD_OPERATIONS[self._operation(payload)](payload, old)
            if reads is None:  # This write reads more than the per-record check can name.
                raise write_conflict('Workspace revision changed.')
        # No connection, transaction or advisory lock survives agent/domain work.
        progress['applied'] = True
        result = apply(state,base)
        new = self._flatten(state)
        changes = {key:value for key,value in new.items() if key not in old or old[key] != value}
        removed = old.keys() - new.keys()
        # Refuse a value JSON cannot hold (NaN, bytes, a set) before any lock is taken. A row equal to the one
        # loaded is never written, so only the changed rows need the check.
        _encode(rows_to_json(changes))
        _encode(result)
        revision = _revision()
        record = {'fingerprint':fingerprint,'parent':base,'revision':revision,'result':result}
        receipts[operation_id] = record
        edits = {}
        for key,edit in state.receipt_edits.items():
            if key not in receipts:
                raise ValueError('Cannot correct a missing receipt.')
            edits[key] = edit(copy.deepcopy(receipts[key]))
        with self._connect() as conn:
            seq = conn.execute('SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s FOR UPDATE', (self.workspace,)).fetchone()[0]
            if _identity_guard is not None:
                self._verify_identity_outbox(conn,*_identity_guard,operation_id,payload)
            replay = conn.execute('SELECT fingerprint,revision,parent,result,withdrawn_by FROM gizmo_pg_receipts '
                                  'WHERE workspace=%s AND scope=%s AND operation_id=%s',
                                  (self.workspace,self.scope,operation_id)).fetchone()
            if replay:
                if replay[0] != fingerprint:
                    raise Conflict('Operation ID already used for a different request.')
                # Leave the transaction before consulting authorization below.
                record = dict(zip(('fingerprint','revision','parent','result','withdrawn_by'),replay))
                receipts[operation_id] = record
            else:
                current = conn.execute('SELECT revision FROM gizmo_pg_scopes WHERE workspace=%s AND scope=%s',
                                       (self.workspace,self.scope)).fetchone()[0]
                if current != base:
                    raise _raced('Concurrent workspace publication; reload and revalidate.')
                if expected_revision is not None and expected_revision != base and per_record:
                    self._check_untouched(conn, expected_revision, changes, removed | reads, state._changes)
                for scope,guard in (self.source_guards or {}).items():
                    current_source = conn.execute('SELECT revision FROM gizmo_pg_scopes WHERE workspace=%s AND scope=%s',
                                                  (self.workspace,scope)).fetchone()
                    if current_source is None or current_source[0] != guard:
                        raise write_conflict('Source changed during validation; reload and revalidate.')
                # A claimed job can expire while validation runs. Reject a stale
                # submit/checkpoint even if no competing worker has reclaimed it.
                self._lease_fence(old, new, payload)
                seq += 1
                conn.execute('INSERT INTO gizmo_pg_revisions(workspace,scope,revision,seq,parent) VALUES (%s,%s,%s,%s,%s)',
                             (self.workspace,self.scope,revision,seq,base))
                for (collection,key),value in changes.items():
                    self._put_record(conn,collection,key,value,revision,seq)
                for collection,key in removed:
                    conn.execute('DELETE FROM gizmo_pg_records WHERE workspace=%s AND scope=%s AND collection=%s AND record_id=%s',
                                 (self.workspace,self.scope,collection,key))
                    self._history(conn,collection,key,None,revision,seq)
                bindings = self._path_bindings(conn,state._changes.keys())
                denied = self._denied_among(conn,{key for ids in bindings.values() for key in ids})
                for path,raw in state._changes.items():
                    if not self._path_allowed(conn,path,denied,bindings):
                        raise PermissionError('Cannot overwrite a withdrawn or unauthorized source.')
                    conn.execute('INSERT INTO gizmo_pg_files VALUES (%s,%s,%s,%s,%s,%s)',
                                 (self.workspace,path,revision,seq,raw,hashlib.sha256(raw).hexdigest() if raw is not None else None))
                if state.original_bytes:
                    import postgres_originals
                    postgres_originals.publish(self,conn,state.original_bytes)
                self._sync_sources(conn,state,changes,revision,payload.get('tool') if isinstance(payload,dict) else None)
                self._sync_lifecycle(conn,state,changes,revision)
                if self.scope == 'core':
                    self._sync_input_terms(conn,state,changes,removed)
                for key,item in {operation_id:record,**edits}.items():
                    conn.execute('INSERT INTO gizmo_pg_receipts VALUES (%s,%s,%s,%s,%s,%s,%s,%s) '
                                 'ON CONFLICT(workspace,scope,operation_id) DO UPDATE SET result=EXCLUDED.result,withdrawn_by=EXCLUDED.withdrawn_by',
                                 (self.workspace,self.scope,key,item['fingerprint'],item['revision'],item['parent'],_json(item['result']),item.get('withdrawn_by')))
                conn.execute('INSERT INTO gizmo_pg_events(workspace,seq,scope,revision,operation_id,metadata) VALUES (%s,%s,%s,%s,%s,%s)',
                             (self.workspace,seq,self.scope,revision,operation_id,
                              _json({'format':1,'changed_records':len(changes),'removed_records':len(removed),'changed_files':len(state._changes),
                                     'writer':provenance.WRITE.get()})))
                conn.execute('UPDATE gizmo_pg_scopes SET revision=%s WHERE workspace=%s AND scope=%s', (revision,self.workspace,self.scope))
                conn.execute('UPDATE gizmo_pg_workspaces SET seq=%s WHERE workspace=%s', (seq,self.workspace))
        receipts.update(edits)
        if not replay:
            state.published = revision
        return self._receipt(operation_id,record,receipts)

    def _operation(self, payload):
        return (self.scope, payload.get('tool' if self.scope == 'core' else 'method'))

    def _per_record(self, payload):
        """Whether this write's stale expected_revision is checked per record (PER_RECORD_OPERATIONS)."""
        if not isinstance(payload, dict):
            return False
        if any(key in payload for key in APPROVAL_FIELDS):
            return False  # A write carrying the user's approval keeps the whole-scope check.
        name = self._operation(payload)[1]
        return isinstance(name, str) and self._operation(payload) in PER_RECORD_OPERATIONS

    def _check_untouched(self, conn, expected, changes, removed, files):
        """Refuse a write based on expected when a record or file it changes or reads changed after expected.

        Per-record optimistic concurrency: a stale expected revision is accepted when
        nothing this write changes (records, deletions, files) or reads (records, passed
        with the deletions) was published after it and no purge ran since. Runs under the workspace row lock, after the scope
        revision was found unchanged since this write's load.
        """
        row = conn.execute('SELECT seq FROM gizmo_pg_revisions WHERE workspace=%s AND scope=%s AND revision=%s',
                           (self.workspace,self.scope,expected)).fetchone()
        if row is None:
            raise write_conflict('Workspace revision changed.', per_record=True)
        since = row[0]
        # Purging scrubs historical and current payloads without a record version.
        if conn.execute("SELECT 1 FROM gizmo_pg_events WHERE workspace=%s AND kind='purge' AND seq>%s LIMIT 1",
                        (self.workspace,since)).fetchone():
            raise write_conflict('Workspace revision changed.', per_record=True)
        keys = sorted({*changes, *removed})
        if keys and conn.execute('SELECT 1 FROM gizmo_pg_record_versions v JOIN unnest(%s::text[],%s::text[]) AS k(collection,record_id) '
                                 'ON v.collection=k.collection AND v.record_id=k.record_id '
                                 'WHERE v.workspace=%s AND v.scope=%s AND v.seq>%s LIMIT 1',
                                 ([c for c,_ in keys],[k for _,k in keys],self.workspace,self.scope,since)).fetchone():
            raise write_conflict('Workspace revision changed: a record this write changes or reads was changed after expected_revision.',
                                 per_record=True)
        if files and conn.execute('SELECT 1 FROM gizmo_pg_files WHERE workspace=%s AND path=ANY(%s) AND seq>%s LIMIT 1',
                                  (self.workspace,sorted(files),since)).fetchone():
            raise write_conflict('Workspace revision changed: a file this write changes was changed after expected_revision.',
                                 per_record=True)

    def _lease_fence(self,old,new,payload):
        # Domain code checks its injectable clock (used in deterministic tests).
        # CAS fences every concurrent attempt, including expiry/reclaim. Wall time
        # is checked by the domain again via a supplied publication validator when
        # an integration needs validation to span a long external operation.
        for key,previous in old.items():
            if key[0] not in ('jobs','work_items') or previous.get('status') != 'claimed':
                continue
            current = new.get(key)
            if current and current.get('attempt',0) < previous.get('attempt',0):
                raise Conflict('Worker fencing token cannot decrease.')
            if (current != previous and current and current.get('attempt') == previous.get('attempt')
                    and current.get('status') not in ('cancelled',)
                    and self.clock() >= previous.get('expires_at',0)):
                raise Conflict('Worker lease expired during validation; submission rejected.')

    def _history(self,conn,collection,key,value,revision,seq):
        conn.execute('INSERT INTO gizmo_pg_record_versions VALUES (%s,%s,%s,%s,%s,%s,%s)',
                     (self.workspace,self.scope,collection,key,revision,seq,_json(value) if value is not None else None))

    def _put_record(self,conn,collection,key,value,revision,seq):
        kind = COLLECTIONS.get(collection,'field' if collection == '__fields__' else 'extension')
        conn.execute('INSERT INTO gizmo_pg_records(workspace,scope,collection,record_id,kind,revision,payload,status,domain,worker,attempt,expires_at) '
                     'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(workspace,scope,collection,record_id) '
                     'DO UPDATE SET revision=EXCLUDED.revision,payload=EXCLUDED.payload,status=EXCLUDED.status,domain=EXCLUDED.domain,'
                     'worker=EXCLUDED.worker,attempt=EXCLUDED.attempt,expires_at=EXCLUDED.expires_at',
                     (self.workspace,self.scope,collection,key,kind,revision,_json(value),value.get('status'),value.get('domain'),
                      value.get('worker'),value.get('attempt') if kind=='job' else None,value.get('expires_at') if kind=='job' else None))
        self._history(conn,collection,key,value,revision,seq)

    def _sync_sources(self,conn,state,changes,revision,tool=None):
        if self.scope != 'core':
            return
        sources = {(collection,key):value for (collection,key),value in changes.items()
                   if collection in ('inputs','source_registry','withdrawn_inputs','withdrawn_records')}
        denied = self._denied_among(conn,{key for _,key in sources}.union(*map(_refs,sources.values())))
        for (collection,key),value in sources.items():
            if 'withdrawn' in value and type(value['withdrawn']) is not bool:
                raise ValueError('Source withdrawal flag must be boolean.')
            withdrawn = collection.startswith('withdrawn_') or value.get('withdrawn',False)
            existing = conn.execute('SELECT withdrawn,allowed_roles FROM gizmo_pg_sources WHERE workspace=%s AND source_id=%s', (self.workspace,key)).fetchone()
            roles = value.get('allowed_roles',existing[1] if existing else sorted(ROLES))
            if not isinstance(roles,list) or not roles or any(role not in ROLES for role in roles):
                raise ValueError('Source allowed_roles must contain supported connection roles.')
            if not withdrawn and (key in denied or _refs(value) & denied or (existing and existing[0])):
                raise PermissionError('Withdrawn or unauthorized sources cannot be resurrected by ingestion.')
            # Source refresh carries provenance, never access policy: a later
            # ingestion cannot widen roles an operator previously narrowed.
            if tool == 'source_ingestion' and existing and set(roles) - set(existing[1]):
                raise PermissionError('Source ingestion cannot widen an existing source access policy.')
            coverage = value.get('coverage')
            conn.execute('INSERT INTO gizmo_pg_sources(workspace,source_id,path,revision,withdrawn,allowed_roles,coverage,origin,metadata) '
                         'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(workspace,source_id) DO UPDATE SET '
                         'path=COALESCE(EXCLUDED.path,gizmo_pg_sources.path),revision=EXCLUDED.revision,withdrawn=EXCLUDED.withdrawn,'
                         'allowed_roles=EXCLUDED.allowed_roles,coverage=EXCLUDED.coverage,origin=EXCLUDED.origin,metadata=EXCLUDED.metadata',
                         (self.workspace,key,value.get('path'),revision,withdrawn,roles,
                          coverage if isinstance(coverage,str) else json.dumps(coverage) if coverage else None,
                          value.get('source_uri') or value.get('url'),_json(value)))

    def _sync_lifecycle(self,conn,state,changes,revision):
        """Persist stable lifecycle constraints and explicit dependency edges."""
        for (collection,key),value in changes.items():
            if collection != 'batches':
                continue
            conn.execute('INSERT INTO gizmo_pg_batches VALUES (%s,%s,%s,%s,%s,%s) '
                         'ON CONFLICT(workspace,scope,batch_id) DO UPDATE SET status=EXCLUDED.status,revision=EXCLUDED.revision',
                         (self.workspace,self.scope,key,value['domain'],value['status'],revision))
        for (collection,key),value in changes.items():
            if collection in ('jobs','work_items'):
                spec=value['spec']
                conn.execute('INSERT INTO gizmo_pg_jobs VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) '
                             'ON CONFLICT(workspace,scope,job_id) DO UPDATE SET batch_id=EXCLUDED.batch_id,status=EXCLUDED.status,'
                             'attempt=EXCLUDED.attempt,worker=EXCLUDED.worker,lease_expires_at=EXCLUDED.lease_expires_at,revision=EXCLUDED.revision',
                             (self.workspace,self.scope,key,value.get('type',spec['type']),spec['version'],value.get('batch_id'),
                              value['status'],value['attempt'],value.get('worker'),value.get('expires_at'),revision))
                if value['attempt'] and value.get('worker'):
                    conn.execute('INSERT INTO gizmo_pg_attempts VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) '
                                 'ON CONFLICT(workspace,scope,job_id,attempt) DO UPDATE SET status=EXCLUDED.status,'
                                 'lease_expires_at=EXCLUDED.lease_expires_at,checkpoint=EXCLUDED.checkpoint,result=EXCLUDED.result,revision=EXCLUDED.revision',
                                 (self.workspace,self.scope,key,value['attempt'],value['worker'],value['status'],value['expires_at'],
                                  _json(value.get('checkpoint')),_json(value.get('result')),revision))
                for old in value.get('history',[]):
                    if old.get('attempt') and old.get('status') == 'expired':
                        conn.execute('UPDATE gizmo_pg_attempts SET status=%s WHERE workspace=%s AND scope=%s AND job_id=%s AND attempt=%s',
                                     ('expired',self.workspace,self.scope,key,old['attempt']))
            elif collection == 'claims':
                for version in value.get('versions',[]):
                    conn.execute('INSERT INTO gizmo_pg_claim_versions VALUES (%s,%s,%s,%s,%s,%s,%s) '
                                 'ON CONFLICT(workspace,claim_id,version) DO UPDATE SET protected=EXCLUDED.protected,payload=EXCLUDED.payload,revision=EXCLUDED.revision',
                                 (self.workspace,key,version['version'],value['domain'],bool(version.get('protected')),_json(version),revision))
            elif collection == 'domains':
                conn.execute('UPDATE gizmo_pg_contract_versions SET active=false WHERE workspace=%s AND domain=%s',(self.workspace,key))
                for version,item in value.get('versions',{}).items():
                    conn.execute('INSERT INTO gizmo_pg_contract_versions VALUES (%s,%s,%s,%s,%s,%s,%s) '
                                 'ON CONFLICT(workspace,domain,version) DO UPDATE SET active=EXCLUDED.active,payload=EXCLUDED.payload,revision=EXCLUDED.revision',
                                 (self.workspace,key,int(version),item.get('candidate_id'),int(version)==value.get('active_version'),_json(item),revision))
            elif collection == 'candidates' and value.get('validation'):
                validation=value['validation']
                conn.execute('INSERT INTO gizmo_pg_evaluations VALUES (%s,%s,%s,%s,%s,%s)',
                             (self.workspace,key,revision,validation['passed'],validation.get('assessment','unspecified'),_json(validation)))
        jobs=state.get('jobs',{})
        if any(collection in ('jobs','batches') for collection,key in changes):
            for job_id,job in jobs.items():
                dependencies=set(job.get('depends_on',[]))
                batch=state.get('batches',{}).get(job.get('batch_id'))
                if batch and job.get('type') not in ('claim-extract','claim-reconcile'):
                    dependencies.update(batch['root_work_ids'])
                if job.get('type')=='domain-evaluate':
                    candidate=state.get('candidates',{}).get(job.get('inputs',{}).get('candidate_id'),{})
                    if candidate.get('work_id'):
                        dependencies.add(candidate['work_id'])
                dependencies.discard(job_id)
                conn.execute('DELETE FROM gizmo_pg_dependencies WHERE workspace=%s AND scope=%s AND job_id=%s', (self.workspace,self.scope,job_id))
                for dependency in dependencies:
                    conn.execute('INSERT INTO gizmo_pg_dependencies VALUES (%s,%s,%s,%s)', (self.workspace,self.scope,job_id,dependency))

    def health(self):
        with self._connect() as conn:
            row = conn.execute('SELECT current_setting(\'server_version\'),r.rolsuper,w.seq FROM pg_roles r '
                               'CROSS JOIN gizmo_pg_workspaces w WHERE r.rolname=current_user AND w.workspace=%s', (self.workspace,)).fetchone()
        return {'backend':'postgresql','schema':1,'workspace':self.workspace,'scope':self.scope,'role':self.role,
                'server_version':row[0],'superuser_connection':row[1],'event_position':row[2]}

    def claim_subscriber(self,subscriber,owner,lease_seconds=60):
        if self.role != 'operator':
            raise PermissionError('Subscriber management requires the operator connection.')
        if not subscriber or not owner or not 1 <= lease_seconds <= 300:
            raise ValueError('Subscriber identity, owner and a bounded lease are required.')
        with self._connect() as conn:
            conn.execute('INSERT INTO gizmo_pg_subscribers(workspace,subscriber) VALUES (%s,%s) ON CONFLICT DO NOTHING', (self.workspace,subscriber))
            row = conn.execute('UPDATE gizmo_pg_subscribers SET generation=generation+1,owner=%s,lease_until=clock_timestamp()+(%s*interval \'1 second\') '
                               'WHERE workspace=%s AND subscriber=%s AND (lease_until IS NULL OR lease_until<=clock_timestamp() OR owner=%s) '
                               'RETURNING generation,position', (owner,lease_seconds,self.workspace,subscriber,owner)).fetchone()
            if not row:
                raise Conflict('Subscriber lease belongs to another owner.')
            return {'subscriber':subscriber,'owner':owner,'generation':row[0],'position':row[1]}

    def pending_events(self,subscription,limit=100):
        if not 1 <= limit <= 1000:
            raise ValueError('Use a bounded event limit.')
        with self._connect() as conn:
            position = self._subscriber(conn,subscription,lock=False)
            rows = conn.execute('SELECT seq,scope,revision,kind,metadata FROM gizmo_pg_events WHERE workspace=%s AND seq>%s ORDER BY seq LIMIT %s',
                                (self.workspace,position,limit)).fetchall()
            return [dict(zip(('seq','scope','revision','kind','metadata'),row)) for row in rows]

    def _subscriber(self,conn,subscription,lock=True):
        row = conn.execute('SELECT position FROM gizmo_pg_subscribers WHERE workspace=%s AND subscriber=%s AND owner=%s '
                           'AND generation=%s AND lease_until>clock_timestamp()' + (' FOR UPDATE' if lock else ''),
                           (self.workspace,subscription['subscriber'],subscription['owner'],subscription['generation'])).fetchone()
        if not row:
            raise Conflict('Subscriber lease expired or fencing token is stale.')
        return row[0]

    def process_event(self,subscription,seq,updates=None):
        """Atomic idempotent projection effect + delivery receipt + cursor advance.

        External side effects must use their own idempotency receipt. Notifications
        are optional hints; durable polling starts from the stored position.
        """
        if self.role != 'operator':
            raise PermissionError('Projection mutation requires the operator connection.')
        updates = updates or {}
        _encode(updates)
        with self._connect() as conn:
            position = self._subscriber(conn,subscription)
            if seq <= position:
                return {'status':'replayed','position':position}
            next_row = conn.execute('SELECT seq FROM gizmo_pg_events WHERE workspace=%s AND seq>%s ORDER BY seq LIMIT 1',
                                    (self.workspace,position)).fetchone()
            if not next_row or next_row[0] != seq:
                raise Conflict('A subscriber must acknowledge the next committed event.')
            for key,payload in updates.items():
                if not isinstance(key,str) or not 1<=len(key)<=200 or not isinstance(payload,dict):
                    raise ValueError('Projection entries require a bounded key and object payload.')
                references=_refs(payload)
                numeric_metadata=bool(payload) and set(payload)<= {'value','count','sequence'} and all(type(v) in (int,float,bool) for v in payload.values())
                if not references and not numeric_metadata:
                    raise ValueError('Content-bearing projections require source identities; only numeric counters may be unbound.')
                known={row[0] for row in conn.execute('SELECT source_id FROM gizmo_pg_sources WHERE workspace=%s AND source_id=ANY(%s)',(self.workspace,list(references)))}
                if references-known:
                    raise ValueError('Projection references an unknown source identity.')
                if references & self._denied(conn):
                    raise PermissionError('Projection would expose unavailable source content.')
                conn.execute('INSERT INTO gizmo_pg_projections VALUES (%s,%s,%s,%s) ON CONFLICT(workspace,subscriber,key) '
                             'DO UPDATE SET payload=EXCLUDED.payload', (self.workspace,subscription['subscriber'],key,_json(payload)))
            conn.execute('INSERT INTO gizmo_pg_deliveries(workspace,subscriber,seq) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING',
                         (self.workspace,subscription['subscriber'],seq))
            conn.execute('UPDATE gizmo_pg_subscribers SET position=%s WHERE workspace=%s AND subscriber=%s',
                         (seq,self.workspace,subscription['subscriber']))
            return {'status':'processed','position':seq}

    def projection(self,subscriber):
        with self._connect() as conn:
            denied = self._denied(conn)
            return {key:value for key,value in conn.execute('SELECT key,payload FROM gizmo_pg_projections WHERE workspace=%s AND subscriber=%s',
                                                            (self.workspace,subscriber)) if not (_refs(value) & denied)}

    def purge_withdrawn(self):
        """Erase retained source payloads and dependent private payloads.

        Current access is already denied at withdrawal. This explicit operator
        action also scrubs history, typed versions, attempts and projections.
        Backups and external copies have a separate retention lifecycle.
        """
        if self.role != 'operator':
            raise PermissionError('Purging requires the operator connection.')
        with self._connect() as conn:
            seq=conn.execute('SELECT seq FROM gizmo_pg_workspaces WHERE workspace=%s FOR UPDATE',(self.workspace,)).fetchone()[0]
            sources=conn.execute('SELECT source_id,path,withdrawn,metadata FROM gizmo_pg_sources WHERE workspace=%s',(self.workspace,)).fetchall()
            denied={key for key,path,withdrawn,metadata in sources if withdrawn}
            while True:
                following=denied | {key for key,path,withdrawn,metadata in sources if _refs(metadata)&denied}
                if following==denied:break
                denied=following
            if not denied:
                return {'purged_sources':0,'verified_absent':True}
            # Include every path a withdrawn source ever occupied, before its
            # history rows are scrubbed below.
            paths=sorted({path for path,ids in self._path_bindings_uncached(conn).items() if set(ids)&denied}
                         | {path for key,path,_,_ in sources if key in denied and path})
            conn.execute('UPDATE gizmo_pg_files SET content=NULL,sha256=NULL WHERE workspace=%s AND path=ANY(%s)',(self.workspace,paths))
            # Indexed terms are derived from the purged bytes and go with them.
            conn.execute('DELETE FROM gizmo_pg_input_terms WHERE workspace=%s AND source_id=ANY(%s)',(self.workspace,sorted(denied)))
            affected_jobs=set();affected_candidates=set();affected_claims=set()
            # All historical rows are scanned: an older candidate/attempt can
            # retain support which is no longer present in its current revision.
            for table in ('gizmo_pg_records','gizmo_pg_record_versions'):
                rows=conn.execute(f'SELECT scope,collection,record_id,revision,payload FROM {table} WHERE workspace=%s AND payload IS NOT NULL',(self.workspace,)).fetchall()
                for scope,collection,key,revision,payload in rows:
                    if collection.startswith('withdrawn_'):continue
                    if key not in denied and not (_refs(payload)&denied):continue
                    if collection in ('jobs','work_items'):affected_jobs.add((scope,key))
                    if collection=='candidates':affected_candidates.add(key)
                    if collection=='claims':affected_claims.add(key)
                    if collection in ('claims','retired_claims') and payload.get('versions') and not (_refs(payload['versions'][-1])&denied):
                        scrubbed=copy.deepcopy(payload)
                        scrubbed['versions']=[({'version':v['version'],'status':'withdrawn'} if _refs(v)&denied else v) for v in payload['versions']]
                        conn.execute(f'UPDATE {table} SET payload=%s WHERE workspace=%s AND scope=%s AND collection=%s AND record_id=%s AND revision=%s',
                                     (_json(scrubbed),self.workspace,scope,collection,key,revision))
                    else:
                        conn.execute(f'DELETE FROM {table} WHERE workspace=%s AND scope=%s AND collection=%s AND record_id=%s AND revision=%s',
                                     (self.workspace,scope,collection,key,revision))
            for scope,key in affected_jobs:
                conn.execute('UPDATE gizmo_pg_attempts SET checkpoint=NULL,result=NULL WHERE workspace=%s AND scope=%s AND job_id=%s',(self.workspace,scope,key))
            for claim_id,version,payload in conn.execute('SELECT claim_id,version,payload FROM gizmo_pg_claim_versions WHERE workspace=%s',(self.workspace,)).fetchall():
                if _refs(payload)&denied:
                    conn.execute('DELETE FROM gizmo_pg_claim_versions WHERE workspace=%s AND claim_id=%s AND version=%s',(self.workspace,claim_id,version))
            conn.execute('DELETE FROM gizmo_pg_evaluations WHERE workspace=%s AND candidate_id=ANY(%s)',(self.workspace,list(affected_candidates)))
            conn.execute("UPDATE gizmo_pg_contract_versions SET payload=jsonb_build_object('version',version,'source_status','withdrawn') "
                         'WHERE workspace=%s AND candidate_id=ANY(%s)',(self.workspace,list(affected_candidates)))
            # Current and historical domain rows can embed contract/review details
            # without direct source bindings; candidate identity supplies the edge.
            for table in ('gizmo_pg_records','gizmo_pg_record_versions'):
                for scope,key,revision,payload in conn.execute(f"SELECT scope,record_id,revision,payload FROM {table} WHERE workspace=%s AND collection='domains' AND payload IS NOT NULL",(self.workspace,)).fetchall():
                    changed=False
                    for version,item in payload.get('versions',{}).items():
                        if item.get('candidate_id') in affected_candidates:
                            payload['versions'][version]={'version':item['version'],'candidate_id':item['candidate_id'],'source_status':'withdrawn','contract':{'predicates':{}}}
                            changed=True
                    if changed:
                        conn.execute(f"UPDATE {table} SET payload=%s WHERE workspace=%s AND scope=%s AND collection='domains' AND record_id=%s AND revision=%s",(_json(payload),self.workspace,scope,key,revision))
            for scope,key,result in conn.execute('SELECT scope,operation_id,result FROM gizmo_pg_receipts WHERE workspace=%s',(self.workspace,)).fetchall():
                if _refs(result)&denied:
                    conn.execute('UPDATE gizmo_pg_receipts SET result=%s WHERE workspace=%s AND scope=%s AND operation_id=%s',(_json(_redact(result,denied)),self.workspace,scope,key))
            for key,path,_,metadata in sources:
                if key in denied:
                    conn.execute('UPDATE gizmo_pg_sources SET withdrawn=true,metadata=%s WHERE workspace=%s AND source_id=%s',(_json({'source_id':key,'status':'withdrawn'}),self.workspace,key))
            conn.execute('DELETE FROM gizmo_pg_projections WHERE workspace=%s',(self.workspace,))
            base=conn.execute("SELECT revision FROM gizmo_pg_scopes WHERE workspace=%s AND scope='core'",(self.workspace,)).fetchone()[0]
            revision=_revision();seq+=1
            conn.execute("INSERT INTO gizmo_pg_revisions(workspace,scope,revision,seq,parent) VALUES (%s,'core',%s,%s,%s)",(self.workspace,revision,seq,base))
            conn.execute("UPDATE gizmo_pg_scopes SET revision=%s WHERE workspace=%s AND scope='core'",(revision,self.workspace))
            conn.execute('UPDATE gizmo_pg_workspaces SET seq=%s WHERE workspace=%s',(seq,self.workspace))
            conn.execute("INSERT INTO gizmo_pg_events(workspace,seq,scope,revision,operation_id,kind,metadata) VALUES (%s,%s,'core',%s,%s,'purge',%s)",
                         (self.workspace,seq,revision,'purge-'+uuid.uuid4().hex,_json({'format':1,'purged_sources':len(denied)})))
        # Not even until the next read: what this process kept may hold the text just erased.
        snapshot_cache.CACHE.clear()
        from image_capture import Originals
        vault=Originals(self)
        for source_id in denied:
            if source_id.startswith('input-') and len(source_id)==70:vault.erase(source_id)
        return {'purged_sources':len(denied),'verified_absent':False,
                'verification':'Payload scrub completed; no claim of physical media or backup erasure.',
                'backup_erasure':'Existing backups require separate retention enforcement.'}


def rows_to_json(rows):
    return [[collection,key,value] for (collection,key),value in rows.items()]
