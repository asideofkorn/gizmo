# Local PostgreSQL workspace

PostgreSQL is an explicit backend for Core, Evolution and generic Work together.
The Git backend remains available for existing workspaces and for the first-try
workspace that `gizmo-core quickstart` creates. A PostgreSQL
root contains `postgres.json`; an invalid or unavailable database fails closed,
without falling back to Git. No operational Git repository is required.

## Install and start

Moving from a first-try workspace made by `gizmo-core quickstart`? Follow these steps, then
[docs/QUICKSTART.md](docs/QUICKSTART.md#moving-to-postgresql) says how to switch your apps. With a pipx
install, add the driver with `pipx install --force 'gizmo-core[postgres] @ git+https://github.com/asideofkorn/gizmo'`
and clone the repository for `local-postgres.sh`, which the package doesn't include.

Install PostgreSQL 17 using your operating system package manager. On macOS,
`brew install postgresql@17` installs binaries; do not enable a shared service.
Install the reviewed package with `python -m pip install '.[postgres]'` in a
Python 3.12+ virtual environment. The following uses a new private runtime path:

```sh
export PG_BIN="$(brew --prefix postgresql@17)/bin"  # macOS; omit if binaries are on PATH
export GIZMO_PG_HOME="$HOME/.local/share/gizmo-postgres"
sh local-postgres.sh init
sh local-postgres.sh health
export GIZMO_POSTGRES_DSN="host=$GIZMO_PG_HOME/socket port=55439 dbname=gizmo_local user=gizmo_runtime"
gizmo-core-postgres --root "$HOME/.local/share/gizmo-personal" init personal-local
gizmo-core-postgres --root "$HOME/.local/share/gizmo-personal" health
gizmo-core --workspace "$HOME/.local/share/gizmo-personal" call get_backend_identity
```

The cluster listens on a private Unix socket only. The runtime role is not a
superuser. The socket DSN contains no password; if using credentials, keep them
in a protected environment/libpq service, never in Git, tool arguments or logs.
Do not point this setup at an existing database. `init` applies the versioned,
checksummed schema and creates empty revision scopes; repeat initialization with
the same identity is safe. Unsupported schema/identity changes fail closed.
No automatic Git-store import occurs.

Stop with `sh local-postgres.sh stop`; restart with `sh local-postgres.sh start`.
`status` checks the cluster process; `health` checks connectivity. Keep the same
runtime path/port when invoking these commands. Use a short socket path (Unix
socket path length is platform-limited).

## Roles and sources

`postgres.json` identifies backend, format, workspace, DSN environment name and
maximum connection role. Separate config roots can bind the same database
workspace with `role` set to `operator`, `proposer`, `reviewer` or `reader`, and
`artifact_root` set to the same absolute private originals directory. The
operator profile may narrow itself; a worker config cannot acquire operator or
reviewer capability through tool arguments. OS configuration and DB credentials
remain trusted operator controls, not an adversarial-process sandbox. Runtime
queries and row-level security both scope database rows to the configured
workspace. Workers should receive only MCP tools, never the operator files or SQL
credentials.

Operator: `--write --execute`; proposer: `--evolution-worker-id proposer-1`;
reviewer: `--evolution-worker-id reviewer-1 --repair-reviewer`; reader: no write
flags. All profiles expose `get_backend_identity`. Verify backend/workspace,
profile/runtime SHA and the worker skill digest before switching clients together.
The PostgreSQL profile permits only one active batch across the workspace.
Reasoning runs outside transactions; claim attempts and lease expiry fence results.

Only explicitly admitted sources should be ingested. Existing domain validators
still apply to canonical records. Keep provider identities/revisions, coverage,
authorship and unknown dates. `capture_input` accepts `captured: null` when the
original date is unknown. Changes preserve historical bytes; explicit
`get_input_passage(..., historical=true)` returns retained historical evidence,
not a current-validity assertion. Current withdrawal and source permissions still
apply. Revisions are opaque and separate for Core, Evolution and Work.

## Concurrent writes

Each scope (Core, Evolution, Work) still has one revision, and every publication
advances it in commit order under the workspace row lock, so reads, backups and
the event sequence see one gapless history. A stale revision is handled like this:

- By default a write still refuses an `expected_revision` that is not the
  current one. A few operations are checked per record instead, listed in
  `PER_RECORD_OPERATIONS` (`postgres_store.py`): task edits and
  status changes (`update_task`, `set_task_status`) on a stored task. Each entry
  names the records its outcome reads (for these, the task and its withdrawal
  tombstone), and the check covers them along with what the write changes. A
  task write that reads more (one quoting priority or due-date evidence, which
  reads the source text, or one on a legacy task derived from a pending
  observation) and any write carrying an approval are checked against the whole
  scope. Their outcome depends only on those records and on checks their apply
  runs against current state. Every other write, such as an identity merge, a
  correction, a withdrawal, an approval, a rule, a claim capture (a later-dated
  capture closes an earlier claim only in the view, without changing its
  record), a contract review or `execute_operation`, keeps the whole-scope check, because it can rest
  on a record it reads without changing: a merge changes only the merged-away
  handle, so a stale view of the surviving handle must still be refused.
- An operation checked per record conflicts only when a record it reads, or a
  record or source file it changes, was published after the `expected_revision`
  it names. A stale revision is accepted when none of those moved since. A write
  that changes a record someone else changed since its revision is refused with
  "Workspace revision changed", and so is a write that recreates a record deleted since. An unknown revision,
  or one older than a purge, is refused too. Each top-level field outside the
  collections counts as one record, so two writes that change the same field
  conflict. Captures that only add a record ignore the revision, as before.
- When another publication in the scope commits between a write's load and its
  commit, the server validates and applies the write again on the new state, so
  its domain checks always read what is current, and commits only if nothing
  committed in between. A write checked against the whole scope whose revision
  is no longer current after the race is refused at that point, as before; the
  retry helps writes that name no revision (captures, worker and Work writes) and
  the operations checked per record. It tries up to 24 times, sleeping a random time between
  attempts that grows from at most 5 ms to at most 250 ms: about 4.6 s of sleep
  at worst, 2.3 s on average, plus one state load and one run of the write per
  attempt. Any lock the caller holds stays held meanwhile. After the last attempt
  it returns the conflict. A race found while loading state is retried for every
  write. Evolution writes pin Core evidence for their checks, so once one has run
  it is not run again: a race with another Evolution write at commit still
  returns a conflict.
- Race errors raised outside a write, such as "Workspace changed while loading;
  retry." from a read, are ordinary conflicts (`Conflict`); retry the call.
- A retry with the same operation ID returns the original receipt.
- A save loads the workspace once per attempt, writes and validates only the
  records it changed, and checks access against just the sources it touches and
  what they cite, read from the database at that moment. It commits as one
  transaction: if the connection drops first, nothing is saved, and a retry with
  the same operation ID saves it once.

Records are a collection and record ID (a task, an input, a claim, a contract
draft); the checks use the existing version history, so there is no schema
change. Run `tests/load_write_concurrency.py` against a test database to see the
conflict rate with the earlier whole-workspace rule and the current one. The
Git-backed store keeps the whole-workspace check.

## Backup and recovery

```sh
gizmo-core-postgres --root "$HOME/.local/share/gizmo-personal" backup /private/path/new-backup
gizmo-core-postgres --root /private/path/new-restored-root restore /private/path/new-backup restored-personal
```

Backup takes one consistent workspace snapshot plus hash-checked referenced
originals, written as files wherever the workspace keeps them. Restore puts them
back where they were: in files or in the database. It includes receipts, historical payloads, jobs/attempts,
contracts/evaluations, outbox and subscriber progress. It excludes unrelated
workspaces, credentials and logs. Restore requires a new directory and workspace
identity, verifies all hashes, preserves opaque revisions and durable progress,
and releases subscriber ownership leases. Verify the restored source/history,
receipt replay, originals and worker checkpoints before routing traffic.
Backups contain private data and need the same retention/access policy as sources.
Reapply current withdrawal/access restrictions before serving an older backup.

After PostgreSQL accepts writes, switching to the old Git workspace loses those
writes. Roll back to a compatible PostgreSQL runtime against the same state, or
restore and reconcile every later receipt/event before resuming. If write
preservation cannot be demonstrated, remain stopped and repair forward.

## Where originals are kept

The original bytes of images, PDFs and videos are files in the private originals
folder by default. A workspace can keep them in its database instead. Choose that
when a process that serves the workspace should have no access to any folder, or when
you want one thing to back up and guard.

```sh
gizmo-core-postgres --root "$HOME/.local/share/gizmo-personal" move-originals --to database
```

- **The move.** It applies the current schema, copies every original a current record
  names, checks each copy against its recorded size and SHA-256, then switches the
  workspace in one transaction. The workspace stays in use while it copies; saves wait
  only for the switch. A missing or damaged original stops it, and nothing is switched.
  Running it again carries on. `--to files` moves everything back.
- **The earlier copies stay** until you erase them. Check the workspace, take a new
  backup, then run `clean-originals --unused-copies`, which first checks every original
  in use. This cannot be undone.
- **Every process agrees.** The location is a row in the database
  (`gizmo_pg_original_location`), not a setting in `postgres.json`. Update every server
  and worker to a version with this command before moving: an older one looks only in
  the folder. Before rolling back to an older version, move back to files.
- **Saves.** In the database, an original commits in the same transaction as its record.
  The database itself checks each row's size and hash.
- **Withdrawal** erases the bytes in both places. A connection that isn't allowed to
  erase them still withdraws the record, so no read returns the file, and its answer says
  the bytes remain. The operator's `clean-originals` erases those.
- **Size.** The database grows by the size of the originals, at most 20 MiB each.

### A login that can add originals but not erase them

To run a server under its own database login, grant it only what it needs. For originals
that is:

```sql
GRANT SELECT ON gizmo_pg_original_location TO example_server;
GRANT SELECT, INSERT ON gizmo_pg_originals TO example_server;
```

Without `UPDATE` and `DELETE`, nothing that login runs can change or erase an original,
and only the operator's `clean-originals` or `purge-withdrawn` erases what it withdrew.
Row-level security keeps rows to the workspace the connection names, so a login meant for
one workspace also needs a policy that fixes that name. Upload links still keep their link
table in a folder beside the originals folder.

## Search index

Input search uses a derived term index (`gizmo_pg_input_terms`) holding exactly the
terms retrieval scores on. Writes keep it current in the publishing transaction.
It is not backed up. Before each search, one statement checks that the index covers
every visible input at its current fingerprint; if not, search falls back to the
full scan, so a missing or stale index is slower, never incomplete. Withdrawal
and purge remove indexed terms with the source.

Databases created before the index, and every restore, start without index rows.
Apply the schema and build the index (operator profile):

```sh
gizmo-core-postgres --root "$HOME/.local/share/gizmo-personal" reindex-search
```

## What a server keeps between reads

Loading a workspace is most of what a read costs, and most reads follow one that
saw the same data. So a server process keeps what its last reads loaded and uses
it for the next read when nothing changed (`snapshot_cache.py`).

- **What is kept.** For one version of one workspace: the loaded state of each scope
  and role this process read, with its receipts, plus the role's withheld source IDs
  and file-path bindings. File contents, checked evidence and answers are not kept.
  Roles never share an entry. A write always loads its own copy and never uses this.
- **When it is used.** Every read first asks the database, inside its own read-only
  transaction, for the workspace's sequence number, the revisions of all three scopes,
  the database's identity and the row versions of the tables the kept data comes from.
  What was kept is used only if all of them are the same, so a save, a withdrawal, a
  role change or a purge by any process shows on the next read. If the database can't be
  reached, the read fails as before.
- **When something changed.** If every publication since was a plain addition or change,
  the read fetches only those rows and brings everything kept up to its own snapshot
  (`snapshot_changes.py`). Anything else drops everything kept, and the read loads the
  workspace again: a withdrawal or removal, a purge, a restricted or changed source, a
  row that is or cites something the role may not see, `seq` moved by hand, a restored
  history, or more than 200 publications or 2,000 rows. What was loaded in full 10
  minutes ago is never brought up again, only dropped.
- **How long.** Everything is dropped 120 seconds after the last read that used it, by
  a timer that also runs in an idle process. The parent of `serve-socket` keeps nothing.
- **Erasure.** `purge-withdrawn` empties its own process at once. Another process that
  read the text before the purge drops it at its next read. If it is idle, it asks the
  database every 5 seconds whether anything but saves that removed nothing was published, and
  drops everything if so, if the question fails, or if it has no answer after 5 more seconds. So idle processes let go
  within about 5 seconds of a purge, 10 if the database doesn't answer. Time the computer
  is asleep doesn't count, and a read already running keeps its rows until it ends. Dropped
  memory is released, not overwritten, so this is not a claim that the bytes are gone from
  RAM, swap or a hibernation file; restart the servers after a purge if that matters.
- **Memory.** `GIZMO_SNAPSHOT_CACHE_MB` (default 128) is the most a process keeps,
  by an estimate of four times the data's size. A state that would pass the limit is
  loaded for every read, as before.
- **Turning it off.** Start the servers with `GIZMO_SNAPSHOT_CACHE_MB=0`. Reads then run
  the same statements as before this existed, and nothing is kept.
  `GIZMO_SNAPSHOT_ADVANCE=0` turns off only the bringing up to date: any publication then
  makes the next read load everything, and an idle process drop it.
- **Metrics.** Request metrics count `snapshot_cache_hits` and `snapshot_cache_misses`
  (loaded states used again, and loaded), `snapshot_cache_skips` (loaded but not kept),
  `snapshot_cache_advances` (reads that brought what was kept up to date by its changes), and
  `snapshot_cache_scans` (row versions read, only after another commit in the server).

**Direct SQL.** Gizmo's own code always moves the sequence number and a revision when it
changes data. Hand-written SQL that doesn't is still noticed at the next read, because a
changed, added or deleted row changes the row versions. It is not noticed by the idle check,
which looks only at the sequence number and revisions: an idle process can hold the old rows
for up to 120 seconds, without showing them. To avoid that, run
`UPDATE gizmo_pg_workspaces SET seq=seq+1 WHERE workspace='...'` in the same transaction.

## Shared local server

Instead of letting each app start its own `gizmo-core ... serve` process, you can run one shared server and have the apps connect through a small relay, so a deploy reaches every app without restarting any of them:

```sh
gizmo-core --workspace "$PROFILE" --write serve-socket --socket ~/.gizmo/run/core-write.sock
```

- **Access.** The socket's folder must be owner-only (0700), the socket is created 0600, and the server refuses peers running as another user. It opens no TCP port.
- **Isolation.** Each connection runs in its own child process forked from the warm parent, so a slow call in one app never blocks another.
- **Reads and saves together.** Each read call runs all its queries in one read-only repeatable-read transaction, so it sees the database as of its first query. A save from another app at the same moment neither waits for the read nor fails it; the next read sees the save. Saves still refuse an edit to a record that changed after the revision it names (see Concurrent writes).
- **Authority.** The profile flags work as they do for `serve`. `--apply` (with `--write`) lets clients apply previews the user confirmed, through `execute_operation`, without `--execute`'s evolution review tools. Worker identities and `--file-root` are refused, and the server reads no local files by path.
- **Clients.** Apps launch `gizmo_relay.py --socket <path>`, a standard-library script. It is installed outside the release folders, at a path that stays the same across deploys.
- **Deploys.** When the server restarts, the relay reconnects and replays the app's own `initialize`. A call in flight at that moment gets a retryable error; reuse its `operation_id`.
- **New tools.** After reconnecting, the relay compares the server's tools with the list the app last fetched. If they differ, it sends the app `notifications/tools/list_changed` once, and an app that acts on it fetches the new list without a reconnect. An app that ignores the message keeps its old list until its Gizmo connection is reopened. The server instructions an app read when it connected are not refreshed either way.
- **Relay updates.** When its own file is replaced (atomically, as `install.sh mcp` and each deploy do), a running relay restarts itself in place once no call is waiting for an answer. Apps don't restart. A file that is incomplete, still changing, or doesn't compile is skipped. Set `GIZMO_RELAY_SELF_UPDATE=0` in the app's relay environment to turn this off.

## Qualification

Set `GIZMO_TEST_PG_DSN` to a disposable migrated local database and run the installed
package's synthetic tests. PostgreSQL tests never seed production. Unset it for
the ordinary Git-only suite. Real-source manifests, private archived corpora and
fresh-source evaluation results belong outside this reusable package.
