"""Git-backed local workspace. One dedicated ref publishes data and receipts together."""

import hashlib
import json
import os
import re
from pathlib import Path
import re
import subprocess
import tempfile
import provenance
import request_metrics
import read_session


# Git variables a caller may set for the workspace's Git: they only choose which config files are read
# (a sandbox sets GIT_CONFIG_GLOBAL=/dev/null so Git never reads the home folder). Every other GIT_
# variable, such as GIT_DIR or GIT_CONFIG_PARAMETERS, could point Git elsewhere or inject settings.
GIT_CONFIG_FILES = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")


def git_env():
    """The process environment for workspace Git, without GIT_ variables other than GIT_CONFIG_FILES."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in GIT_CONFIG_FILES}


class Conflict(ValueError):
    """Changed request or workspace revision; reload before submitting new work."""


def write_conflict(message, per_record=False):
    """A Conflict raised because the workspace moved under a write. Only these are counted in the
    write_conflicts metric (and per_record ones in write_conflicts_per_record); a reused operation ID
    or a domain refusal is not a write conflict."""
    error = Conflict(message)
    error.write_conflict = "per_record" if per_record else "revision"
    return error


REVISION_CHANGED = "Workspace revision changed"


def counted(transact):
    """Count one write attempt per transact call, and its write conflict once if it ends in one.

    A stale-revision refusal (strict or per-record) whose expected revision this store can show is not in its history
    (knows_revision is False, such as a revision from another Gizmo workspace) is not a conflict: nothing
    moved under the write. It counts write_unknown_revision instead and is marked unknown_revision, which
    Core turns into its "not a revision of this workspace" refusal. Counts only: no operation ID, argument
    or writer reaches the metrics."""
    def call(self, operation_id, payload, expected_revision, *args, **kwargs):
        request_metrics.count("write_attempts")
        try:
            return transact(self, operation_id, payload, expected_revision, *args, **kwargs)
        except Conflict as error:
            kind = getattr(error, "write_conflict", None)
            if (kind and str(error).startswith(REVISION_CHANGED)
                    and getattr(self, "knows_revision", lambda _: None)(expected_revision) is False):
                error.write_conflict, error.unknown_revision = None, True
                request_metrics.count("write_unknown_revision")
            elif kind:
                request_metrics.count("write_conflicts")
                if kind == "per_record":
                    request_metrics.count("write_conflicts_per_record")
            raise
    call.__name__, call.__doc__ = transact.__name__, transact.__doc__
    return call


def since_filter(writer, since):
    """Whether a stored writer was recorded at or after since (an ISO 8601 UTC time ending in Z)."""
    at = writer.get("at") if isinstance(writer, dict) else None
    return isinstance(at, str) and (since is None or at >= since)


_STATE = ".gizmo-core/state.json"
_REF = "refs/heads/gizmo-core-state"
# Every supported release reads and writes this layout. A state document
# without a marker is format 1. A future incompatible layout must declare a
# higher format, so older runtimes refuse it instead of rewriting it.
STORAGE_FORMAT = 1


def _document(raw, path, revision):
    doc = json.loads(raw)
    found = doc.get("format", STORAGE_FORMAT)
    if found != STORAGE_FORMAT:
        raise Conflict(f"{path} at {revision} uses storage format {found}; this Core supports storage "
                       f"format {STORAGE_FORMAT}. Install a Core release that supports it. Nothing was changed.")
    return doc


_COMMIT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class _BlobReader:
    """One `git cat-file --batch` serving a read session's file reads in turn; the session closes it."""

    def __init__(self, process):
        self.process, self.broken = process, False

    def read(self, name):
        """(type, body) for name, (None, None) when it is missing, or (b"error", None) once the process fails."""
        try:
            self.process.stdin.write(name.encode() + b"\n")
            self.process.stdin.flush()
            header = self.process.stdout.readline().rstrip(b"\n").split(b" ")
            if len(header) != 3 or not _COMMIT_ID.fullmatch(header[0].decode("ascii", "replace")):
                if header[-1] in (b"missing", b"ambiguous"):
                    return None, None  # "<name> missing": no content follows
                raise OSError("Unexpected cat-file output.")
            body = self.process.stdout.read(int(header[2]) + 1)
            if len(body) != int(header[2]) + 1:
                raise OSError("cat-file ended early.")
            return header[1], body[:-1]
        except (OSError, ValueError):
            self.broken = True  # The stream may be out of step, so later reads use their own Git call.
            return b"error", None

    def close(self):
        try:
            self.process.stdin.close()
            self.process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
        finally:
            self.process.stdout.close()


def _encode(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode()


def _path(name):
    if not isinstance(name, str) or not name or "\\" in name or "\0" in name:
        raise ValueError("Invalid workspace path.")
    parts = name.split("/")
    if any(part in {"", ".", ".."} or part.casefold().startswith(".git")
           for part in parts) or parts[0] in {".gizmo-core", ".gizmo-workspace"}:
        raise ValueError("Invalid workspace path.")
    return name


class Snapshot(dict):
    """State and canonical domain files pinned to a single commit."""

    def __init__(self, store, revision, state):
        super().__init__(state)
        self._store = store
        self._revision = revision
        self._changes = {}
        self._listing = None
        self._fetched = {}
        self.receipt_edits = {}

    def source_revision(self, path):
        """Pin a committed file to the revision that last changed it in this snapshot."""
        path = _path(path)
        # Walking history is costly and its answer is fixed for a commit, so a request asks once.
        return read_session.memo('source_revision', (str(self._store.root), self._revision, path), lambda:
            self._store._git("log", "-1", "--format=%H", self._revision, "--", path).stdout.decode().strip())

    def source_bytes(self, path, revision):
        """Read an earlier version of a file on this workspace snapshot's lineage."""
        if not self._store._ancestor(revision, self._revision):
            raise ValueError("Source revision is outside this workspace history.")
        return self._store._blob(revision, _path(path))

    def prefetch_sources(self, wanted):
        """PostgreSQL fetches these (path, revision) files together. Here one cat-file process already serves them."""

    def paths(self, prefix=""):
        if prefix:
            _path(prefix.rstrip("/"))
        # The commit's tree never changes, so list it once per snapshot rather than once per lookup.
        if self._listing is None:
            names = self._store._git("ls-tree", "-r", "--name-only", "-z", self._revision).stdout
            self._listing = frozenset(name.decode() for name in names.split(b"\0") if name)
        visible = set(self._listing)
        visible.update(self._changes)
        visible.difference_update(name for name, raw in self._changes.items() if raw is None)
        return sorted(name for name in visible if name.startswith(prefix)
                      and not name.startswith(".gizmo-core/") and name != ".gizmo-workspace")

    def exists(self, path):
        """Whether one path is present, without listing the whole tree when it isn't listed yet."""
        _path(path)
        if path in self._changes:
            return self._changes[path] is not None
        if self._listing is not None:
            return path in self._listing
        return self._store._git("cat-file", "-e", f"{self._revision}:{path}", check=False).returncode == 0

    def read_bytes(self, path):
        _path(path)
        if path in self._changes:
            if self._changes[path] is None:
                raise FileNotFoundError(path)
            return self._changes[path]
        if path in self._fetched:
            return self._fetched[path]
        return self._store._blob(self._revision, path)

    def prefetch(self, paths):
        """Read the given committed files in one Git call; later read_bytes calls are served from memory."""
        # A newline would end the batch line early, so such a path keeps its single-file read.
        wanted = sorted({_path(p) for p in paths if p not in self._changes and p not in self._fetched and "\n" not in p})
        if wanted:
            self._fetched.update(self._store._blobs(self._revision, wanted))

    def read_json(self, path):
        return json.loads(self.read_bytes(path))

    def write_bytes(self, path, value):
        _path(path)
        if not isinstance(value, bytes):
            raise TypeError("Expected bytes.")
        self._changes[path] = value

    def write_json(self, path, value):
        self.write_bytes(path, _encode(value))

    def remove(self, path):
        """Remove a committed file from the next publication. History keeps it until purged."""
        _path(path)
        self._changes[path] = None


class Store:
    ref = _REF
    state_path = _STATE
    follow_head = True

    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)
        top = self._git("rev-parse", "--show-toplevel", check=False)
        if top.returncode or Path(os.fsdecode(top.stdout.rstrip(b"\n"))) != self.root:
            raise ValueError("Expected the root of a dedicated Git workspace.")
        self._check_workspace()

    @request_metrics.measured("git", "git_calls")
    def _git(self, *args, data=None, index=None, check=True):
        env = git_env()
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        return subprocess.run(["git", "-C", str(self.root), *args], input=data,
                              capture_output=True, env=env, check=check)

    def _blob(self, rev, path):
        return read_session.memo('blob', (str(self.root), rev, path), lambda: self._read_blob(rev, path))

    @request_metrics.measured("blob", "blob_reads")
    def _read_blob(self, rev, path):
        # In a read session every file read goes through one cat-file process instead of one Git call each.
        reader = self._session_reader()
        if reader is not None and "\n" not in rev + path:
            kind, body = reader.read(f"{rev}:{path}")
            if kind is None:
                raise FileNotFoundError(path)
            if kind == b"blob":
                return body
        blob = self._git("show", f"{rev}:{path}", check=False)  # a tree, or a reader that failed
        if blob.returncode:
            raise FileNotFoundError(path)
        return blob.stdout

    def _blobs(self, rev, paths):
        """Read many files at one revision with a single Git call. Missing paths and non-files are left out."""
        found = self._batch([(rev, path) for path in paths])
        return {path: found[rev, path] for path in paths if (rev, path) in found}

    @request_metrics.measured("blob", "blob_reads")
    def _batch(self, names):
        """Read many (revision, path) files with a single Git call. Missing paths and non-files are left out."""
        out = self._git("cat-file", "--batch", data="".join(f"{rev}:{path}\n" for rev, path in names).encode()).stdout
        found, at = {}, 0
        for name in names:
            end = out.index(b"\n", at)
            header, at = out[at:end].split(b" "), end + 1
            if header[-1] in (b"missing", b"ambiguous"):
                continue  # "<name> missing": no content follows, and the name may hold spaces
            size = int(header[2])
            if header[1] == b"blob":
                found[name] = out[at:at + size]
            at += size + 1
        return found

    def _check_workspace(self):
        entry = self._git("ls-tree", "HEAD", "--", ".gizmo-workspace", check=False)
        if not entry.stdout.startswith(b"100644 blob "):
            raise ValueError("Commit a regular .gizmo-workspace marker in this dedicated workspace.")
        trees = self._git("worktree", "list", "--porcelain", "-z").stdout.split(b"\0")
        if f"branch {self.ref}".encode() in trees:
            raise ValueError("Keep the Core publication ref separate from checked-out branches.")

    def _initial_revision(self):
        return self._git("rev-parse", "HEAD").stdout.decode().strip()

    def _session_reader(self):
        """The read session's cat-file process for this workspace, started on first use; None outside a session."""
        session = read_session.CURRENT.get()
        if session is None:
            return None
        reader = session.snapshot(("git-cat-file", str(self.root)), lambda: (self._start_reader(), None))[0]
        return None if reader.broken else reader

    @request_metrics.measured("git", "git_calls")
    def _start_reader(self):
        return _BlobReader(subprocess.Popen(["git", "-C", str(self.root), "cat-file", "--batch"],
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, env=git_env()))

    def _ancestor(self, older, newer):
        return read_session.memo('ancestry', (str(self.root), older, newer), lambda: self._check_ancestor(older, newer))

    def _check_ancestor(self, older, newer):
        # In a read session, answer from one listing of newer's history instead of one Git call per question.
        if read_session.CURRENT.get() is not None and _COMMIT_ID.fullmatch(older) and _COMMIT_ID.fullmatch(newer):
            return older in read_session.memo('lineage', (str(self.root), newer), lambda: self._lineage(newer))
        return self._git("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    def _lineage(self, revision):
        """Every commit revision descends from, itself included, as merge-base --is-ancestor counts them."""
        listed = self._git("rev-list", revision, "--", check=False)
        return frozenset(listed.stdout.decode().split()) if listed.returncode == 0 else frozenset()

    def restricted_ids(self):
        """What this connection may not read whatever its withdrawal. A Git workspace has no per-role sources."""
        return frozenset()

    def knows_revision(self, revision):
        """False when revision can be shown not to be in this workspace's history: a PostgreSQL revision, or
        a full commit ID this repository doesn't have. True when it is a commit here. None when it can't
        tell (anything else), so callers keep their usual message."""
        if not isinstance(revision, str):
            return None
        if revision.startswith("pg:"):
            return False
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
            return None
        try:
            found = self._git("cat-file", "-e", f"{revision}^{{commit}}", check=False).returncode == 0
        except Exception:
            return None
        return found

    def historical_state(self, revision):
        """The state published at an earlier revision of this workspace."""
        try:
            return _document(self._blob(revision, self.state_path), self.state_path, revision)["data"]
        except FileNotFoundError:
            return {}

    def changed_paths(self, older, newer):
        """Workspace files that differ between two revisions, without Core's own state files."""
        names = self._git("diff", "--name-only", "--no-renames", "-z", older, newer).stdout.split(b"\0")
        return {name.decode() for name in names if name and not name.startswith(b".gizmo-core/")}

    def _load(self):
        session = read_session.CURRENT.get()
        if session is not None:
            session.guard(self)
        return read_session.memo('state', (str(self.root), self.ref, self.state_path, self.follow_head), self._load_uncached)

    @request_metrics.measured("snapshot", "state_loads")
    def _load_uncached(self):
        self._check_workspace()
        tip = self._git("rev-parse", "--verify", self.ref, check=False)
        previous = tip.stdout.decode().strip() if tip.returncode == 0 else None
        revision = previous or self._initial_revision()
        if self.follow_head and previous:
            head = self._initial_revision()
            if not self._ancestor(head, previous):
                if not self._ancestor(previous, head):
                    raise Conflict(f"Workspace HEAD and {self.ref} diverged. Review and merge "
                                   "the Core branch into the seed branch before continuing.")
                if self._git("diff", "--quiet", previous, head, "--", self.state_path,
                             check=False).returncode != 0:
                    raise Conflict("Reserved Core state changed on the seed branch. Restore "
                                   "the published state file before continuing.")
                revision = head
        try:
            doc = _document(self._blob(revision, self.state_path), self.state_path, revision)
        except FileNotFoundError:
            doc = {"data": {}, "receipts": {}}
        return revision, previous, Snapshot(self, revision, doc["data"]), doc["receipts"]

    def read(self):
        request_metrics.count("state_reads")
        rev, _, state, _ = self._load()
        attempt = request_metrics.CURRENT.get()
        if attempt is not None:
            attempt.revisions[self.ref.rsplit("/", 1)[-1]] = rev
        return rev, state

    def _receipt(self, key, record, tip, receipts=None):
        # A withdrawn capture answers retries with its tombstone, published by
        # the withdrawal. It never points back at the commit holding the content.
        if record.get("withdrawn_by"):
            if receipts is None:
                receipts = self._load()[3]
            withdrawal = receipts[record["withdrawn_by"]]
            published = self._receipt(record["withdrawn_by"], withdrawal, tip, receipts)
            return {"operation_id": key, "revision": published["revision"], "result": record["result"]}
        # HEAD can incorporate the publication ref through a merge's second
        # parent. Identify the original single-parent publication, not the merge.
        parent = record["parent"]
        lineage = self._git("rev-list", "--ancestry-path", "--parents", f"{parent}..{tip}")
        for line in lineage.stdout.decode().splitlines():
            candidate, *parents = line.split()
            if parents == [parent]:
                try:
                    doc = json.loads(self._blob(candidate, self.state_path))
                except FileNotFoundError:
                    continue
                if doc["receipts"].get(key) == record:
                    return {"operation_id": key, "revision": candidate, "result": record["result"]}
        raise Conflict("Original operation publication is missing from the workspace history.")

    def receipt(self, operation_id):
        tip, _, _, receipts = self._load()
        if operation_id in receipts:
            return self._receipt(operation_id, receipts[operation_id], tip, receipts)
        return None

    def receipts(self, operation_ids):
        """Find many receipts' publications with one history walk and one state read, as receipt() would.
        Unknown IDs are left out."""
        tip, _, _, receipts = self._load()
        wanted = {key: receipts[key] for key in operation_ids if key in receipts}
        # Withdrawn and imported legacy receipts keep their own lookup.
        plain = {key: record for key, record in wanted.items()
                 if not record.get("withdrawn_by") and not record.get("legacy_core")}
        found = {}
        parents = sorted({record["parent"] for record in plain.values()})
        if len(parents) > 1:
            base = self._git("merge-base", "--octopus", *parents, check=False)
            bottom = base.stdout.decode().split()[0] if base.returncode == 0 and base.stdout.strip() else None
        else:
            bottom = parents[0] if parents else None
        if bottom:
            # Every commit after a common ancestor of the parents: each receipt's original
            # publication is a single-parent child of its parent among them, as in _receipt.
            children = {}
            for line in self._git("rev-list", "--parents", f"{bottom}..{tip}").stdout.decode().splitlines():
                candidate, *rest = line.split()
                if len(rest) == 1 and rest[0] in parents:
                    children.setdefault(rest[0], []).append(candidate)
            blobs = self._batch([(c, self.state_path) for p in parents for c in children.get(p, [])])
            docs = {}
            for key, record in plain.items():
                for candidate in children.get(record["parent"], []):
                    if (candidate, self.state_path) not in blobs:
                        continue
                    if candidate not in docs:
                        docs[candidate] = json.loads(blobs[candidate, self.state_path])
                    if docs[candidate]["receipts"].get(key) == record:
                        found[key] = {"operation_id": key, "revision": candidate, "result": record["result"]}
                        break
        for key, record in wanted.items():
            if key not in found:
                found[key] = self._receipt(key, record, tip, receipts)
        return found

    def writer_of(self, operation_id):
        """The writer stored with an operation's receipt, or None (unknown operation, or saved before
        writers were recorded). Provenance only: never an input to a permission or approval decision."""
        record = self._load()[3].get(operation_id)
        return dict(record["writer"]) if record and isinstance(record.get("writer"), dict) else None

    def writers(self, since=None):
        """Every stored writer recorded at or after since, one per operation, for counts."""
        return [dict(record["writer"]) for record in self._load()[3].values()
                if since_filter(record.get("writer"), since)]

    @counted
    def transact(self, operation_id, payload, expected_revision, apply):
        if read_session.CURRENT.get() is not None:
            raise PermissionError("Cannot publish from a read-only request scope.")
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("A stable operation ID is required.")
        writer = provenance.writer()
        token = provenance.WRITE.set(writer)
        try:
            return self._transact(operation_id, payload, expected_revision, apply, writer)
        finally:
            provenance.WRITE.reset(token)

    def _transact(self, operation_id, payload, expected_revision, apply, writer):
        base, previous_oid, state, receipts = self._load()
        fingerprint = hashlib.sha256(_encode(payload)).hexdigest()
        previous = receipts.get(operation_id)
        if previous is not None:
            if previous["fingerprint"] != fingerprint:
                raise Conflict("Operation ID already used for a different request.")
            return self._receipt(operation_id, previous, base, receipts)
        if expected_revision is not None and expected_revision != base:
            raise write_conflict("Workspace revision changed.")
        result = apply(state, base)
        receipts[operation_id] = {"parent": base, "fingerprint": fingerprint, "result": result, "writer": writer}
        for key, edit in state.receipt_edits.items():
            receipts[key] = edit(receipts[key])
        changes = {**state._changes, self.state_path: _encode({"data": dict(state), "receipts": receipts})}
        with tempfile.TemporaryDirectory() as directory:
            index = Path(directory) / "index"
            self._git("read-tree", base, index=index)
            for path, raw in changes.items():
                if raw is None:
                    self._git("update-index", "--force-remove", "--", path, index=index)
                    continue
                blob = self._git("hash-object", "-w", "--stdin", data=raw).stdout.decode().strip()
                self._git("update-index", "--add", "--cacheinfo", "100644", blob, path, index=index)
            tree = self._git("write-tree", index=index).stdout.decode().strip()
        revision = self._git("-c", "user.name=Gizmo Core", "-c", "user.email=gizmo@localhost",
                             "commit-tree", tree, "-p", base, "-m", "Apply local workspace operation").stdout.decode().strip()
        commands = []
        if self.follow_head:
            head = self._initial_revision()
            if not self._ancestor(head, base):
                raise write_conflict("Workspace HEAD advanced during the operation; reload and revalidate.")
            commands.append(f"verify HEAD {head}")
        expected = previous_oid or "0" * len(base)
        commands.append(f"update {self.ref} {revision} {expected}")
        publish = self._git("update-ref", "--stdin", data=("\n".join(commands) + "\n").encode(),
                            check=False)
        if publish.returncode:
            tip, _, _, latest = self._load()
            record = latest.get(operation_id)
            if record and record["fingerprint"] == fingerprint:
                return self._receipt(operation_id, record, tip, latest)
            raise write_conflict("Concurrent workspace publication; reload and revalidate.")
        return {"operation_id": operation_id, "revision": revision, "result": result}

    def purge_withdrawn(self):
        """Operator-only: rewrite the publication history without withdrawn inputs and records.

        Every Core commit after the seed is rebuilt without the withdrawn input paths, the
        withdrawn inputs' metadata, withdrawn records and tasks, and the original receipts
        that carried their content. Commit IDs held in the state (receipt parents, pinned
        task and event revisions) are remapped, so other receipts and pinned evidence keep
        working. Withdrawn image originals are removed before the history is rewritten.
        Reflogs are expired and unreachable objects pruned, and the report confirms
        the withdrawn content is gone. Refuses while another ref can still reach it.
        """
        tip, previous, state, receipts = self._load()
        withdrawn = dict(state.get("withdrawn_inputs", {}))
        records = dict(state.get("withdrawn_records", {}))
        report = {"rewritten_commits": 0, "withdrawn_inputs": len(withdrawn), "withdrawn_records": len(records),
                  "verified_absent": True}
        if (not withdrawn and not records) or previous is None:
            return report
        head = self._initial_revision()
        chain = self._git("rev-list", "--reverse", "--parents", previous, "^" + head).stdout.decode().split("\n")
        commits = [line.split() for line in chain if line.strip()]
        if any(len(entry) != 2 for entry in commits):
            raise ValueError("The publication history contains merges; purge needs a linear Core history.")
        paths = sorted(row["path"] for row in withdrawn.values())
        blobs = set()
        if paths:
            for line in self._git("log", "--format=", "--raw", "--no-abbrev", previous, "--", *paths).stdout.decode().splitlines():
                fields = line.split()
                if len(fields) >= 4 and line.startswith(":"):
                    blobs.update(f for f in fields[2:4] if set(f) != {"0"})
        tombstones = {key: record for key, record in receipts.items() if record.get("withdrawn_by")}
        task_ids = {key for key, row in records.items() if row.get("kind") == "task"}
        event_ids = set(records) - task_ids
        entity_ids = {e for row in withdrawn.values() for e in row.get("derived_entities", [])}
        identity_ids = {e for row in withdrawn.values() for e in row.get("derived_identity", [])}
        tables = (("inputs", set(withdrawn)), ("events", event_ids), ("personal_tasks", task_ids),
                  ("entities", entity_ids), ("identity_judgements", identity_ids), ("identity_decisions", identity_ids))

        # Upload records: earlier versions named the withdrawn files and held the upload's context. The current
        # record has neither for a withdrawn file (Core removed them at withdrawal), so it replaces every
        # earlier version that names one.
        current_uploads = state.get("uploads", {})

        def names_withdrawn(record):
            return any(entry.get("source_id") in withdrawn for entry in record.get("files", []))

        def scrub(doc):
            data, old = doc["data"], doc["receipts"]
            for key, ids in tables:
                if key in data:
                    data[key] = {k: v for k, v in data[key].items() if k not in ids}
            if "uploads" in data:
                data["uploads"] = {k: (current_uploads[k] if names_withdrawn(v) and k in current_uploads else v)
                                   for k, v in data["uploads"].items() if not names_withdrawn(v) or k in current_uploads}
            for row in data.get("entities", {}).values():
                # Another handle's flag names the withdrawn one by label.
                if any(p.get("entity_id") in entity_ids for p in row.get("possible_same_as", [])):
                    row["possible_same_as"] = [p for p in row["possible_same_as"] if p.get("entity_id") not in entity_ids]
            for key in tombstones:
                if key in old:
                    old[key] = tombstones[key]
            return doc

        def exposed(doc):
            """Count withdrawn rows and original receipts still present in one state document."""
            data, old = doc["data"], doc["receipts"]
            rows = sum(len(ids & set(data.get(key, {}))) for key, ids in tables)
            rows += sum(1 for record in data.get("uploads", {}).values() if names_withdrawn(record))
            return rows + sum(1 for key in tombstones if key in old and not old[key].get("withdrawn_by"))

        docs, needed = {}, bool(blobs)
        for commit, _ in commits:
            doc = _document(self._blob(commit, self.state_path), self.state_path, commit)
            needed = needed or exposed(doc) > 0
            docs[commit] = scrub(doc)
        if needed:
            oldest = commits[0][0]
            holders = [ref for ref in self._git("for-each-ref", "--contains", oldest, "--format=%(refname)").stdout.decode().split()
                       if ref != self.ref]
            for ref in self._git("for-each-ref", "--format=%(refname)").stdout.decode().split():
                if paths and ref != self.ref and self._git("log", "-1", "--format=%H", ref, "--", *paths).stdout.strip():
                    holders.append(ref)
            if holders:
                raise ValueError("Withdrawn content is still reachable from " + ", ".join(sorted(set(holders)))
                                 + ". Remove it there first; nothing was changed.")
        original_ids = sorted(source_id for source_id, row in withdrawn.items()
                              if row.get("capture_kind") == "original_media")
        if original_ids:
            from image_capture import Originals
            vault = Originals(self)
            with vault.write_lock():
                for source_id in original_ids:
                    vault.erase(source_id)
        if not needed:
            return report
        mapping = {}

        def remap(value):
            if isinstance(value, str):
                return mapping.get(value, value)
            if isinstance(value, list):
                return [remap(item) for item in value]
            if isinstance(value, dict):
                return {key: remap(item) for key, item in value.items()}
            return value

        for commit, parent in commits:
            doc = remap(docs[commit])
            message = self._git("show", "-s", "--format=%B", commit).stdout
            with tempfile.TemporaryDirectory() as directory:
                index = Path(directory) / "index"
                self._git("read-tree", commit, index=index)
                for path in paths:
                    self._git("update-index", "--force-remove", "--", path, index=index)
                blob = self._git("hash-object", "-w", "--stdin", data=_encode(doc)).stdout.decode().strip()
                self._git("update-index", "--add", "--cacheinfo", "100644", blob, self.state_path, index=index)
                tree = self._git("write-tree", index=index).stdout.decode().strip()
            mapping[commit] = self._git("-c", "user.name=Gizmo Core", "-c", "user.email=gizmo@localhost",
                                        "commit-tree", tree, "-p", mapping.get(parent, parent),
                                        data=message).stdout.decode().strip()
        new_tip = mapping[previous]
        self._git("update-ref", self.ref, new_tip, previous)
        self._git("reflog", "expire", "--expire=now", "--all")
        self._git("gc", "--prune=now", "--quiet")
        remaining = [b for b in blobs if self._git("cat-file", "-e", b, check=False).returncode == 0]
        leaked = 0
        for commit in self._git("rev-list", "--all").stdout.decode().split():
            try:
                leaked += exposed(json.loads(self._blob(commit, self.state_path)))
            except FileNotFoundError:
                continue
        # Client-chosen operation IDs stay as receipt keys so retries never re-publish; they are
        # reported so the operator knows identifiers remain even though content is gone.
        report.update(rewritten_commits=len(commits), previous_tip=previous, new_tip=new_tip,
                      verified_absent=not remaining and not leaked,
                      kept_operation_ids=len(set(tombstones) | {r["withdrawn_by"] for r in tombstones.values()}))
        if remaining or leaked:
            report["remaining_objects"] = len(remaining) + leaked
        return report
