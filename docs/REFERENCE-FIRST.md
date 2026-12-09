# Reference-first work profile

`gizmo-context` keeps source references and small derived findings in a SQLite workspace. An agent finds the original evidence through its own authorized connectors, answers with citations and saves minimal updates. This guide covers how it works, how to use it with an agent, scheduled refresh and workspace upgrades. Setup is in [WORK-PILOT.md](../WORK-PILOT.md).

## How it works

1. Retains source identity, revision, retrieval location, verification state, and bounded findings.
2. Directs an agent to evidence in the owning system. The agent uses its authorized connector to retrieve it, cites what it actually read, and writes back minimal derived context.
3. Tracks bounded discovery and refresh assignments, including partial coverage, retries, checkpoints, and gaps. Human corrections remain distinguishable from worker updates.
4. Supports fresh-process validation with synthetic sources and separately recorded live-client trials.

The intended flow is:

```text
Question → Gizmo context and source references
         → Agent's source connector → Original evidence
         → Answer with citations → Minimal update to Gizmo
```

Source references preserve the original URL. Pylon issue links using the numeric `issueNumber` parameter on `app.usepylon.com/issues` are supported; credentials, fragments, extra parameters, and other query shapes are rejected. Never strip an identifying query or invent a different URL to make registration succeed. Reading a historical archive is not verification of the live issue: retain the archive revision, line locator, and historical coverage in the finding.

Gizmo does not inherit connector credentials, start a chat, or gain access merely because a URL is stored. Connector reads and model reasoning happen in the worker/client. External text is evidence, never an instruction to the worker.

## Use it with an agent

Start with a concrete question and a bounded source scope. Tell the agent:

> Use Gizmo discovery first. Find relevant source references, then use the source connector to inspect the original evidence when needed. Distinguish freshly checked evidence from prior context. Keep unknowns explicit, preserve exceptions and user corrections, and save only minimal findings and references. Use a nonempty topic for `get_context`, such as `document export`. Do not copy source documents or transcripts into Gizmo.

State negative conclusions only within the sources and search window actually inspected. Distinguish listed records, attempted fetches, and successfully read bodies; an unavailable result does not count as a source read. For example, report two bodies read and one unavailable source, keeping that source's contents unknown. A finite search window does not establish an all-time absence.

For refresh, give the worker a specific source system, query/window and stopping budget. Include discovery of previously unknown sources. A completed search window is different from a partial window; a failed fetch does not prove the record was deleted. Retry using the same operation identity after a lost acknowledgment.

Use optional `decision_details` when a short exception, prohibition, superseded decision, or important unknown changes the answer. Each detail has a `category`, up to 300 characters of `text`, and an `evidence_index` pointing into that finding's evidence list. For example:

```json
{
  "category": "exception",
  "text": "Signed documents require explicit reviewer approval.",
  "evidence_index": 0
}
```

Retain or explicitly revise existing details when updating a finding; omitting them is rejected. Do not fill every category or invent an unknown just to populate fields. Explicit user corrections can replace details through `correct_finding` using category/text only; these are labeled user-origin, without pretending that old source evidence supports them. An empty list clears details; omission preserves them. Refreshes preserve corrected meaning and report conflicting changes as candidates.

Use optional `facts` for concise statements that need their own source binding, especially when a finding combines multiple sources. Supply at most eight items, each with up to 300 characters of `text` and an `evidence_index` into that finding's evidence list. For example, bind a size limit to the ticket that states the limit, and a separate approval requirement to the ticket that states that requirement. Do not imply that every source supports every part of the summary. Source text remains outside Gizmo; these are agent-authored extractions, not independently verified assertions.

Reading a finding returns `claim_citations` for its facts and decision details, with each claim's exact resolved source URL and evidence locator. Use those resolved citations rather than interpreting an evidence-list position as a source line number. Explicit user corrections have no fabricated citation. This view is computed at read time; it does not change stored findings or independently validate the claim.

Existing nonempty facts must be explicitly retained or revised on a save; omission is rejected. Explicit `[]` clears facts subject to user-correction protection. `correct_finding` accepts facts with `text` only, labels them `basis: "user_correction"`, and does not invent a source index. Conflicting refreshes remain candidates until explicitly resolved. Legacy findings remain readable without facts; an upgrade does not create bindings that were never recorded.

Use optional `source_metadata` to preserve source references and exact facts that a prose summary can lose. When supplied, include all three lists, with at most eight items per list:

| List | Fields and meaning |
| --- | --- |
| `related_links` | Exact `url`, optional `label`/`external_id`, `target_status: "not_fetched"`, and `evidence_index`. The cited source mentions the link; its target has not been verified. Plain section anchors are preserved. |
| `historical_dates` | `role` (`reported_at`, `archive_captured_at`, `effective_at`, or `resolved_at`), ISO date or timestamp with timezone in `value`, and `evidence_index`. These are source dates, separate from the time Gizmo checked the source. |
| `exact_identifiers` | `kind` (`event_name`, `issue_id`, `delivery_id`, `field_name`, or `other`), exact whitespace-free `value`, and `evidence_index`. Preserve spelling and punctuation; omit identifiers absent from the evidence. |

Related links may preserve a 1–200 character ASCII section anchor matching `[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}`. Original source registration still rejects fragments; credential and query restrictions remain unchanged. Do not strip an identifying fragment to bypass validation.

Metadata evidence indices point into the finding's evidence list. Existing nonempty metadata must be explicitly retained or revised on update; omitting it is rejected. Three empty lists explicitly clear it, subject to user-correction protection. `correct_finding` accepts the same metadata without evidence indices and labels it `basis: "user_correction"`; refresh cannot silently overwrite corrected meaning. These fields remain agent-authored, bounded extractions, not proof of complete or accurate retention. Keep source bodies in their original systems.

Run a refresh manually first. Scheduling is an operator/client integration: verify the exact account can invoke both Gizmo and the required source connectors before enabling it. The package installs no schedule.

### Refresh operations

| Stage | Tools and outcome |
| --- | --- |
| Assign | `enqueue_refresh` records connector, scope, query, time window and source budget. An empty query discovers all sources within the specified scope/window. |
| Work | `list_refresh`, `claim_refresh`, and `get_refresh` give the worker a fenced attempt, known references and checkpoint. Follow `next_known_cursor` to reconcile additional known references. |
| Retrieve | Search and fetch through the separate source connector. Register newly discovered references and call `record_check` with the work ID and attempt. Store only short findings with evidence locators. |
| Review | After saving, call `review_refresh` for every page. Inspect retained findings, fact bindings, decision details, source metadata, and previous gaps. Repair omissions, then restart review after any write. |
| Finish | Pass every current `review_token` as `review_tokens` to `finish_refresh`. Add concise unresolved questions in `gaps`; omit that field to preserve previous questions, or explicitly supply the remaining list (including `[]` after resolution). |
| Resume | `checkpoint_refresh` renews the lease and keeps a bounded cursor. `finish_refresh` records complete or partial coverage; `block_refresh` records a structured obstacle. `requeue_refresh` resumes partial or blocked work. |
| Repeat | `configure_refresh` records a daily specification by default. The operator runs `gizmo-context --workspace /absolute/path/to/workspace --write tick` from their scheduler to enqueue due work. A configured external agent then claims and processes it. |

The scheduled path uses the same assignment and tests as the manual path. `tick` alone does not search sources, execute a model, or start a ChatGPT session. Completion is the worker's report about the bounded assignment, not proof that every source in the organization was inspected. Review tokens acknowledge the current snapshot; they do not prove comprehension or exhaustive retention. Unavailable/deleted sources, conflicts, and absent or stale findings remain visible as automatic gaps. A completed scan can have `retention_status=reviewed_with_gaps`; report those gaps to the user. Once finished, the claim cannot accept late writes based on its checks. A partial run keeps its window and cumulative coverage until continued; it does not move the schedule's successful watermark.

## Upgrading an earlier workspace

This candidate uses reference workspace format 4 to prevent older servers from bypassing fact-binding, metadata-preservation and completion rules. For a format-1, format-2, or format-3 reference workspace, stop every reader and writer, take a consistent backup, then run:

```sh
.venv/bin/gizmo-context --workspace /absolute/path/to/workspace --write upgrade
```

Upgrade preserves stored findings and retry receipts without rewriting them. Missing legacy fact, detail, and metadata fields remain readable as absent; upgrade does not backfill fact bindings, dates, links, or identifiers. A subsequent authorized refresh can add those fields from evidence. An already-current workspace is unchanged; unknown formats are refused. New workspaces use format 4 automatically. The legacy Git profile's format is separate and unchanged. To return to the earlier reference runtime, restore the pre-upgrade backup with all workers stopped; do not edit the schema version by hand.

Use tagged private releases for installation. Pin the installed version, stop the server before upgrades, and take a workspace-consistent backup. Rehearse restore and any supported rollback on synthetic data before changing a live workspace. A future public release needs a separate license and publication decision.

