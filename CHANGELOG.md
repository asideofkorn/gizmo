# Gizmo changelog

Before a version jump, identify the installed Core version, the build or commit,
the workspace profile, and the worker skill SHA-256. Read every applicable
entry between the current and target builds and apply its upgrade notes in order.
Verify the target against a disposable workspace or a consistent backup copy.
Install intermediate versions only when a release explicitly requires that step.
If you cannot establish the source build or a required transition, report the
gap and keep live writes paused until the upgrade path is confirmed.

When publishing a release, move its notes from **Unreleased** under the
published version and date. Record changes to setup, worker instructions,
storage compatibility and rollback so the notes remain useful across jumps.

## Unreleased

- **Evolution workers.** Adds sealed batches, bounded nested drafting,
  cohort and contextual date evidence, and extraction-coverage reporting.
  Existing jobs keep their original instruction bytes, specification and
  result schema.
- **Before resuming evolution writes.** Upgrade every MCP process using the
  workspace. Sealing a batch, queuing a v4 draft or bootstrapping a nested
  contract can write evolution format 5. Older runtimes reject that format.
  A normal worker action can nominate a v4 draft, so coordinate the upgrade
  before resuming work.
- **Worker handoff.** Restart each connection and verify role and skill SHA-256
  using the [upgrade runbook](REPAIR.md#updating-existing-worker-sessions).
  Verify the build or commit as well as the reported version when comparing
  development builds. Test a fictional assignment and query its results from
  a separate reader before resuming approved live dispatch.
- **Optional desktop dispatch.** The [direct-dispatch pilot](REPAIR.md#optional-direct-dispatch-for-codex-desktop-chats)
  describes how a coordinator can test immediate handoffs between existing
  Codex desktop chats. Upgrading leaves current schedules in place.
- **MCP clients.** Adds SDK tool annotations, capture-receipt recovery and
  original PNG and JPEG handling. Hosted approval persistence and resumption
  and deployed image transport still require qualification. Include the
  private image sidecar in backups once originals are stored.

## 0.9.0.dev8

- Adds separate repair proposal and independent repair-review assignments.
  A reviewer uses `--repair-reviewer` and a different worker ID. Refresh
  that session's instructions before giving it repair work.
- Creating repair work can write evolution format 4. Earlier runtimes reject
  it. Restoring a consistent pre-upgrade copy is the binary rollback path.
- The SQLite reference-first profile has a separate format 4 and [explicit
  upgrade command](README.md#upgrading-an-earlier-pilot-workspace). The Git-backed
  worker instructions do not apply to that store.

## Earlier compatibility boundary

- Beginning with `0.9.0.dev4`, ordinary evolution writes can create format 3.
  Runtimes before dev4 reject it. Preserve a pre-upgrade backup for a binary
  rollback and keep older writers disconnected once the new format is written.
