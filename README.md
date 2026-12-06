# Gizmo

Gizmo gives agents durable, portable knowledge across sessions and clients through MCP and a local CLI. Its aim is to preserve useful facts, decisions, relationships and evidence so the next agent can continue without reconstructing everything from a conversation.

The reference-first work profile keeps source references and small derived findings. An agent finds original evidence through its own authorized connectors, answers the question and saves useful updates. A separate personal profile supports retained inputs, commitments and entity relationships. Each workspace controls its own sources and retention policy.

This is a **private pilot repository**. It contains reusable implementation and synthetic tests. Workspaces, source credentials, tickets, transcripts, messages, and private evaluation results belong outside this repository. Reviewed aggregate results from independently fictional regression fixtures may accompany their harness. No public license has been selected; see [LICENSE-NOTICE.md](LICENSE-NOTICE.md).

## Start the work pilot today

Follow [WORK-PILOT.md](WORK-PILOT.md) for installation, a new isolated workspace, local ChatGPT desktop/Codex or Claude Code configuration, first-session prompts and a small writer/fresh-reader trial. No work records or credentials belong in this repository.

Reusable Core development happens in `openclaw-gizmo/services/gizmo-core`, followed by reviewed allowlisted promotion here. Distribution changes use **feature branches → pull requests → passing CI → merge to main**. See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and current hosting-enforcement limitation. The repository remains private while an open-source release and license are prepared.

## Bounded MCP reads and measurement

`get_context` and `query_domain` return at most 20 ordinary candidates by default;
use `limit` (up to 100) and `offset` with the returned omission/pagination metadata.
Ranking is lexical, and candidates do not prove answer sufficiency. Domain
registration, retrieval status, evidence availability and `answer_sufficiency`
are separate. All relevant source/conflict checks run before ranking. Request
`query_domain(..., include_contract=True)` for full contract inspection, or
`discover_evolution(..., include_details=True)` for detailed discovery.

Saved inputs include expansion metadata. Use
`get_input_passage(source_id, revision, start_line, end_line)` for an exact,
revision-checked passage (up to 200 lines and 20,000 characters). Results retain
source coverage and attribution; changed or withdrawn evidence is rejected.
Full exact-input retrieval remains available. Binary originals use the existing
media operation. A saved recipe without an exact canonical record is labeled
`saved_input_fallback` / `not_established`; unrelated canonical candidates do not
establish that recipe. Historical content does not establish current availability.

Each read caches checks only within that request and rejects concurrent Git-ref
changes before returning. MCP operational metrics are content-minimized and local,
with bounded asynchronous storage and an opt-out. See the
[synthetic replay methodology](evals/mcp-retrieval/README.md) for timing boundaries,
retention, sample counts, manual regression checks and remaining limitations.

## Current status

Core `0.9.0.dev8` is a private ontology-evolution candidate with bounded source capture, leased workers, reviewed declarative contracts and recovery controls. It supports nullable and bounded scalar-list fields, compact worker context and bounded query results with explicit expansion; full contract inspection is opt-in. Earlier fictional qualification and later exploratory corpus trials cover specific behaviors, not production readiness. Source interpretation can still fail semantic review. The [bounded repair workflow](REPAIR.md) now queues source-grounded proposals and independently authorized review before application; protected corrections and history remain preserved.

These capabilities are available:

| Profile | Current behavior | Limit |
| --- | --- | --- |
| Reference-first work (`gizmo-context`, SQLite) | Source references, bounded findings, per-fact citations, protected corrections and resumable refresh assignments. | Source checks are agent-reported. A valid citation is not independent proof that the source supports the claim. |
| Personal context (`gizmo-core`, Git) | Supplied-text capture, observations, commitments, entity handles, contact import and identity reconciliation. | Reconciliation runs by operator command; merges require user confirmation, and merge undo is not implemented. |
| Worker coordination | Separate leased reference refresh and evolution extraction, claim reconciliation, identity and drafting/evaluation jobs. | Reviewers approve contracts; identity merges require user confirmation. No recurring worker is installed. |

Profiles have separate workspaces and workers. They do not automatically share state or dispatch each other's work. The quickstart below uses the reference-first profile.

The evolution store adds stable claims and reviewed declarative contract changes. Independent semantic verification remains future work. Ordinary work-account ChatGPT and scheduled connector execution have not been qualified. Existing synthetic and native-client results establish particular tested behaviors, not general superiority or reliable ambient learning.

## How the reference-first pilot works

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

## Capture and knowledge quality

The design combines best-effort updates from ordinary conversations, explicit capture/review assignments, and independent discovery by authorized source workers. A client may omit a useful update; source workers can recover only what is available in their authorized sources. Information confined to an inaccessible conversation remains a coverage gap.

Keep original authorship, contributor identity, capture method, source support and authority distinct. An agent's summary is derived knowledge even when it cites an original. Explicit user corrections remain protected; unavailable evidence stays unresolved. Accepting provisional knowledge does not make it verified. Claim versions preserve correction history; more complete verification remains roadmap work. No global trust score is assigned to a model or client.

## Bounded ontology evolution candidate

The implemented candidate connects grounded claims, automatic nomination of useful domain changes, durable extraction/reconciliation/drafting jobs, discoverable versioned contracts, and reviewed promotion with migration and rollback.

For example, evidence of concurrent and historical employment may reveal that one employer field is insufficient. A worker proposes dated employment relationships; held-out questions and preservation checks evaluate the proposal; a reviewer approves it; a fresh agent discovers and uses the new contract. Merely adding facts or merging entity handles does not demonstrate this cycle.

Qualification requires the People example and a small second domain using the same machinery, without domain-specific Core changes. It also covers interruption, duplicate work, conflicting evidence, stale proposals and reversible promotion. The earlier runtime remains preserved as a baseline. The [recorded qualification](evals/ontology-evolution/ACCEPTANCE.md) passed 20/20 drafting cycles, 10/10 corrected extraction cycles and 40/40 fresh-reader sessions across Codex and Claude. Initial extraction failures are retained alongside the fix. Both reader arms answered correctly: structured coverage improved, final-answer accuracy did not, and some token costs increased. The fictional fixtures and qualification tools are included here for reproducible follow-up.

Evolution uses a separate Git ref in the personal workspace. Existing observations and the SQLite reference profile retain their own stores. Use `discover_evolution` for its revision and registered contracts, `capture_claim` for source-bound provisional facts, and `query_domain` for projected claims. Exact source IDs, revisions and bounded locators are required. Explicit corrections need a reviewer connection (`--write --execute`); autonomous workers cannot promote contracts.

Connect a scoped worker through MCP (this starts tools, not model inference):

```sh
gizmo-core --workspace /path/to/workspace --evolution-worker-id proposer serve
```

Use the [worker setup guide](REPAIR.md#local-setup) to connect a proposer, a separate repair reviewer, and the operator to the same workspace. Workers fetch `get_evolution_worker_skill`. The [worker upgrade runbook](REPAIR.md#updating-existing-worker-sessions) includes a copyable instruction refresh for each chat. Read the [changelog](CHANGELOG.md) for every crossed version before upgrading, even when installing only the target build.

For existing Codex desktop chats, the [optional direct-dispatch pilot](REPAIR.md#optional-direct-dispatch-for-codex-desktop-chats) shows how to hand work from one chat to the next and verify the Gizmo receipt before advancing.

Choose and record exact models, effort and budgets before a native trial. The legacy `evolve --client` path still uses a default model and is not a qualified execution path for the new strict manifest requirement. Source withdrawal blocks dependent work; deterministic validation is not semantic verification.


Full contributor reputation, broad connectors, permanent scheduling, new database infrastructure and generated executable capabilities are outside this milestone. A later benchmark should compare direct retrieval, a strong Markdown/wiki baseline, selected memory systems and Gizmo on useful answers, evidence fidelity and total cost. It has not been executed.

## Install

For Git-backed ontology/repair workers, follow [local MCP and worker setup](REPAIR.md#local-setup): ChatGPT desktop/Codex, Claude Code, skills, worker counts and bounded prompts. The commands below initialize the separate SQLite reference-first profile.

Requirements: Python 3.12 or newer. The legacy Git workspace profile also requires Git. Install the private package in an isolated environment:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/gizmo-context --help
```

Use a workspace directory **outside this repository**. Initialization is explicit and does not import existing source material:

```sh
.venv/bin/gizmo-context --workspace /absolute/path/to/workspace init
.venv/bin/gizmo-context --workspace /absolute/path/to/workspace call discover '{}'
.venv/bin/gizmo-context --workspace /absolute/path/to/workspace --write serve
```

The last command serves MCP over stdio until the client exits. A desktop/CLI client that supports local stdio MCP can launch it with a configuration equivalent to:

```json
{
  "mcpServers": {
    "gizmo-context": {
      "command": "/absolute/path/to/installation/.venv/bin/gizmo-context",
      "args": ["--workspace", "/absolute/path/to/workspace", "--write", "serve"]
    }
  }
}
```

Omit `--write` for a reader. Give independent workers distinct `--worker-id` values. Separate CLI calls in one check-and-save workflow, and retries after restarting that worker, must reuse the same `--worker-id`; otherwise each process gets a new session identity and cannot reuse the prior check. Paths are operator configuration, not values copied from source records. A hosted chat client needs a supported remote connection path; this stdio configuration alone does not establish one.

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

## Storage and boundaries

The reference profile uses its own SQLite workspace database. The existing `gizmo-core` CLI remains available for the separate Git-backed workspace profile. These profiles have different storage contracts; do not point a work capture flow at the legacy raw-capture tools.

The separate Git-backed profile includes identity reconciliation: `resolve_entity` and `identity_questions` expose candidate identities, rules or model judgments can propose matches, and only an explicit user confirmation merges them. Existing handles continue to resolve after a confirmed merge. This does not add identity merging or raw-source capture to the reference-first profile.

The Git-backed profile retains storage format 1, but older 0.7.x writers do not understand identity decisions. After reconciliation, use the current runtime for writes, withdrawals, and history purges. An older withdrawal can leave derived identity records behind. The evolution store has its own formats, separate from the SQLite reference profile. Consult the [changelog's format boundaries](CHANGELOG.md) before changing versions. Keep a consistent pre-upgrade workspace copy. A contract rollback does not downgrade the store, and restoring an older backup can discard work completed after it was taken.

Reference-first schemas limit the fields and sizes accepted. They do not prove that an agent-authored sentence is nonsensitive or that its interpretation is correct. Source-body retention is excluded from the reference workflow, but findings, source labels, checkpoints and citations can still be sensitive. Keep the workspace and client/model logs in the intended environment and apply its retention policy.

Permissions inherited from sources into derived information, and source-access revocation propagation, are deferred from this pilot. This is not a multi-user authorization system. Existing connector authorization still applies to original-source reads. See [SECURITY.md](SECURITY.md).

## Test

After installing from this repository, run:

```sh
.venv/bin/python run_tests.py
```

The exported suite uses temporary synthetic workspaces and real local process/MCP boundaries. It requires no private checkout, customer account, source credentials, or real source content. Tests live under `tests/` and the included evaluation directories; the runner resolves runtime modules from the installed package. The generic knowledge-evolution suite uses only fictional fixtures and injected reasoning responses: running it does not launch authenticated AI clients or ingest real sources.

Passing these tests establishes the tested runtime behavior. It does **not** establish spontaneous model invocation, semantic extraction quality, ordinary chat compatibility, or scheduled-account access. Those need separately recorded fresh agent sessions with the actual client and connector setup. The [evaluation runbook](evals/reference-first/README.md) describes the synthetic connector and fresh-session trials; [acceptance evidence](evals/reference-first/ACCEPTANCE.md) records what was actually run. The [archive pilot runbook](evals/archive-pilot/README.md) supports a small operator-supplied historical sample without putting it in this repository. Keep real-work evaluation inputs and results in the work environment. The [generic knowledge-evolution runbook](evals/knowledge-evolution/README.md) provides source-entry preparation, four matched arms, bounded capture, independent review checkpoints and fresh readers; its [evaluation protocol](evals/knowledge-evolution/EVALUATION.md) describes interpretation and safeguards. Supply your own authorized source packets and private evaluator materials outside the repository. Native trials require explicit execution and an already authenticated client; no overnight results or private campaign artifacts are exported.

## Repository layout

| Path | Purpose |
| --- | --- |
| `src/gizmo_core/` | Installed command entry points and reusable runtime |
| `tests/` | Synthetic reference-profile, identity, and installation tests |
| `evals/knowledge-evolution/` | Generic private-source runner, protocols and fictional regressions |
| `run_tests.py` | Installed-package test runner |
| `evals/reference-first/` | Synthetic connector, fresh-agent trial runner and acceptance evidence |
| `evals/archive-pilot/` | Generic historical-archive connector and pilot runner; source samples, questions and keys remain operator-local |
| `pyproject.toml` | Private package metadata and pinned runtime dependency |
| `MANIFEST.json` | File digests of the prepared handoff tree |

`MANIFEST.json` describes the prepared files before installation or editing. It is a handoff integrity record, not an authenticity signature or a replacement for review. Source data, previous repository history and personal instructions are not part of the prepared tree.

## Moving to the new private repository

The owner creates the empty private repository. Review this prepared tree before adding it as the initial commit. Do not copy an old `.git` directory or mirror an existing private history. Configure the new remote only after its destination is supplied and verified. Repository creation, remote configuration and pushing are deliberately separate from preparation.

### Upgrading an earlier pilot workspace

This candidate uses reference workspace format 4 to prevent older servers from bypassing fact-binding, metadata-preservation and completion rules. For a format-1, format-2, or format-3 reference workspace, stop every reader and writer, take a consistent backup, then run:

```sh
.venv/bin/gizmo-context --workspace /absolute/path/to/workspace --write upgrade
```

Upgrade preserves stored findings and retry receipts without rewriting them. Missing legacy fact, detail, and metadata fields remain readable as absent; upgrade does not backfill fact bindings, dates, links, or identifiers. A subsequent authorized refresh can add those fields from evidence. An already-current workspace is unchanged; unknown formats are refused. New workspaces use format 4 automatically. The legacy Git profile's format is separate and unchanged. To return to the earlier reference runtime, restore the pre-upgrade backup with all workers stopped; do not edit the schema version by hand.

Use tagged private releases for installation. Pin the installed version, stop the server before upgrades, and take a workspace-consistent backup. Rehearse restore and any supported rollback on synthetic data before changing a live workspace. A future public release needs a separate license and publication decision.

## MCP retrieval measurement

The [synthetic MCP replay](evals/mcp-retrieval/README.md) freezes calls and expected evidence, measures server work and client time, and compares release regressions without model calls or personal data. Metrics stay in a bounded local operational log and do not create knowledge records.
