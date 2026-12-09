# Reviewed source-grounded repair

Core 0.9.0.dev8 adds an automatic queue path from a rejected interpretation to a
source-grounded proposal, separate review, and atomic application. Models still
judge semantic support; valid source references alone do not prove truth.

## Local setup

For the local PostgreSQL backend, follow [POSTGRES.md](POSTGRES.md). Select the
same database workspace for operator, proposer and reviewer; the Git setup below
is for existing Git profiles. Never mix their operational stores.

Use Python 3.12+, Git and a local client that launches stdio MCP servers. This
section targets the Git-backed evolution queue. The separate `gizmo-context`
SQLite refresh queue uses different commands and worker IDs.

### Install and create a workspace

In the standalone Gizmo checkout containing `pyproject.toml`:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/gizmo-core --version
```

You can also install an inspected release wheel into your virtual environment.
It includes the runtime and worker skill. Record the intended release version
and build or checkout commit with the installed executable path.

Choose absolute paths and a **new** workspace outside the code repository. These
commands create an empty store; do not run them against an existing workspace.
The initial commit uses your normal Git author configuration.

```sh
GIZMO_BIN=/absolute/path/to/installation/.venv/bin/gizmo-core
GIZMO_WS=/absolute/path/to/new-workspace
mkdir "$GIZMO_WS"
git -C "$GIZMO_WS" init -b main
printf 'Gizmo workspace\n' > "$GIZMO_WS/.gizmo-workspace"
git -C "$GIZMO_WS" add .gizmo-workspace
git -C "$GIZMO_WS" commit -m 'Initialize empty Gizmo workspace'
"$GIZMO_BIN" --workspace "$GIZMO_WS" call discover
"$GIZMO_BIN" --workspace "$GIZMO_WS" call discover_evolution
```

Expect the installed target `core_version` and no queued work. Capture and explicit
extraction/domain/repair requests create jobs; workers do not fabricate them.
Optional seed schemas remain test fixtures, not an installer feature.

### How many workers?

Start with these roles per workspace:

| Role | Count | Arguments before `serve` | Responsibility |
| --- | --- | --- | --- |
| Proposer | 1 | `--evolution-worker-id proposer-1` | Extraction, reconciliation, drafting/evaluation and repair proposals. |
| Repair reviewer | 1 separate session | `--evolution-worker-id reviewer-1 --repair-reviewer` | Check and apply bounded claim repairs; cannot promote contracts. |
| Operator | You, as needed | `--write --execute` | Authorize sources and work; review/promote contracts. Keep this profile out of worker sessions. |

All point to the same workspace. Each client launches its own MCP process, so no
separate daemon is needed. One proposer batch followed by a fresh reviewer
session is sufficient; two roles need not run simultaneously or use two paid
accounts. Different providers are optional. Different IDs or models do not prove
independent reasoning. Concurrent workers need unique IDs; retain an ID when
resuming its lease/checkpoint.

This is a conservative starting recommendation, not a measured optimal count.
Add a second proposer only after measuring backlog, correctness and quota usage.
An optional fresh reader evaluates outcomes; it is not a third permanent worker.

### ChatGPT desktop / Codex

In ChatGPT desktop, use Settings → MCP servers → Add server, choose STDIO,
enter the executable and arguments, then save/restart. Alternatively use this
entry in the shared host's `config.toml`:

```toml
[mcp_servers.gizmo-proposer]
command = "/absolute/path/to/installation/.venv/bin/gizmo-core"
args = ["--workspace", "/absolute/path/to/workspace", "--evolution-worker-id", "proposer-1", "serve"]
```

For the separate reviewer configuration/session, use server name `gizmo-reviewer`
and these arguments:

```json
["--workspace", "/absolute/path/to/workspace", "--evolution-worker-id", "reviewer-1", "--repair-reviewer", "serve"]
```

Enable only the intended role's connection in each worker session. Inspect `/mcp`
and available tools before work. Use the same executable and workspace in the
separate operator session with arguments
`["--workspace", "/absolute/path/to/workspace", "--write", "--execute", "serve"]`.
Keep the operator connection out of both worker sessions. The setup is documented by
[OpenAI](https://learn.chatgpt.com/docs/extend/mcp); dev8 ordinary ChatGPT worker
acceptance has not been run. Web ChatGPT uses hosted plugins and does not read
local config. Gizmo's HTTP adapter omits evolution worker tools, so this release
does not provide a hosted-web worker connection.

### Claude Code / ordinary Claude desktop

Use separate local client directories for the two roles. In the proposer
client directory:

```sh
claude mcp add --scope local --transport stdio gizmo-proposer -- \
  "$GIZMO_BIN" --workspace "$GIZMO_WS" --evolution-worker-id proposer-1 serve
```

In the reviewer client directory:

```sh
claude mcp add --scope local --transport stdio gizmo-reviewer -- \
  "$GIZMO_BIN" --workspace "$GIZMO_WS" --evolution-worker-id reviewer-1 --repair-reviewer serve
```

Check `claude mcp list` and `/mcp`; disable inherited connections granting another
role or general execution. See [Claude Code MCP setup](https://code.claude.com/docs/en/mcp).
Registration starts no model work.

Ordinary Claude desktop has a different installation surface: Settings → Desktop
app → Extensions → Advanced settings → Install Extension accepts `.mcpb` bundles,
not Python wheels. See [Claude's local server guide](https://support.claude.com/en/articles/10949351-getting-started-with-local-mcp-servers-on-claude-desktop).
No dev8 worker `.mcpb` is included here. The earlier reference-first extension
trial does not qualify these roles. Use Claude Code for this documented local
path until worker extension packaging and acceptance are completed. Hosted Claude
also needs a remote worker integration not supplied by this release.

### Load the skill and run a small batch

Read `skills/gizmo-worker/SKILL.md`, or ask the connected worker to call
`get_evolution_worker_skill` and record its version and SHA-256. That MCP tool
returns instructions; it does not install a skill or implement native MCP skill
registration. Existing jobs retain their pinned instruction bytes.

For Claude Code, optionally copy the skill to
`.claude/skills/gizmo-worker/SKILL.md` in each role's client directory and invoke
`/gizmo-worker`, following [Claude's skill setup](https://code.claude.com/docs/en/skills).
Other clients can follow the fetched instructions or use their supported skill
installation surface. Check the digest in a fresh session before assuming a
saved skill loads automatically.

Before inference, fill in and keep this run record outside the code repository:

```text
Run ID / workspace / Core version:
Proposer: provider, exact model/version, effort, client/version:
Reviewer: provider, exact model/version, effort, client/version:
Orchestrator/evaluator (if any): model/version or deterministic code revision:
Authorized work IDs, domains and evidence:
Limits: 1 assigned job per role initially; time/token/usage limits:
Skill version and SHA-256:
```

Choose models explicitly. If an underlying model or usage limit cannot be
observed, record the limitation; do not invent a pin or call it a controlled
comparison. Strict automated model/budget enforcement remains pending. Serving
MCP requires no API key; model access and quotas belong to the chosen client.
Do not silently fall back to paid APIs.

Proposer prompt, after filling the run record:

> Load get_evolution_worker_skill and confirm its version/hash. Use only the
> proposer connection, pinned model and limits in the run record. List eligible
> work and process at most one authorized job. Claim it, read fresh evidence,
> checkpoint if needed, and submit the exact result schema or a blocker. Stop
> on an empty queue, unavailable evidence or a budget limit. Do not review your
> own proposal or promote contracts. Report the work ID, attempt, receipt and
> observed usage; mark missing telemetry unknown.

Separate reviewer prompt:

> Load get_evolution_worker_skill. Use only the repair-reviewer connection and
> the pinned reviewer model/limits. Process at most one authorized repair-review
> job from another worker. Check original evidence independently; approve, reject
> or block using the pinned schema. Report whether the receipt applied a repair.
> Do not promote contracts or restart exhausted work.

### Verify the connection

Confirm the intended Core version through an ordinary read connection. Workers should expose
`list_evolution_work`, `claim_evolution_work`, `get_evolution_work`,
`submit_evolution_result` and `get_evolution_worker_skill`, without
`review_domain_change`, `correct_claim` or general capture tools. Reviewer tools
have the same names, but that role can claim only repair-review work.

Test one fictional job before a larger batch. Use an operator read connection
for `list_claim_repairs` and `query_domain`. From a fresh session, check claim
versions, citations and correction history. Repair and contract promotion have
separate receipts. Closing the client stops its local server; leases/checkpoints
support later recovery. No schedule or always-on agent is installed. Recurring
execution and source-connector access require testing in the actual account.

### Updating existing worker sessions

1. Record the current build or commit, workspace, worker IDs, skill SHA-256
   and any in-flight work IDs and attempts. Review the [changelog](CHANGELOG.md)
   from the installed build through the target, including skipped entries.
   Pause new dispatch, checkpoint or finish in-flight work under its existing
   instructions, and record any ambiguous write with its original operation ID.
2. Stop all MCP processes using the workspace and take a consistent backup
   before installing the target. Include Git metadata and any private image
   sidecar. Upgrade every writer before allowing evolution writes again.
   Resume an existing lease with its original worker ID and attempt when
   still valid. Leave older job pins and records intact.
3. Restart the operator and worker connections with the target executable.
   From an ordinary read connection, verify the target Core version and
   workspace. On the target build, fetch `get_evolution_worker_skill` and
   record the expected SHA-256. Refresh any separately saved client skill
   from those verified bytes. For each session, send the handoff below
   through an authorized client surface, or paste it into that session.
   MCP serves instructions to clients, while updating a chat or its saved
   instructions is a separate client action.
4. Require a matching acknowledgment from each role before resuming approved
   dispatch. Test one fictional assignment against a disposable workspace,
   then use a separate reader to check claims, citations and applicable
   coverage. A missing tool, mismatched digest or unavailable client is a
   blocker for that session. Keep its dispatch paused until reverified.

Review the [optional desktop dispatch pilot](#optional-direct-dispatch-for-codex-desktop-chats)
if you want to shorten the wait between worker stages. Keep the existing
dispatch schedule while verifying the upgrade.

To hand the refresh to a coordinating client agent:

> Prepare the Gizmo worker upgrade from **[current build or commit]** to
> **[target build or commit]** for **[workspace alias]**. Read the changelog
> entries across the jump. List the affected connections and roles, the
> compatibility steps and the expected skill SHA-256 from the target build.
> Use the runbook to prepare a separate handoff for each existing session.
> Report verified acknowledgments, unreachable sessions and unresolved
> leases separately. Apply changes and send handoffs only where authorized.

Copy this handoff into each worker session after filling the placeholders:

> Refresh your Gizmo worker instructions for **[target build or commit]**.
> Use only **[connection name]** for **[workspace alias]**, with role
> **[proposer or repair reviewer]** and worker ID **[existing ID]**. Verify
> that the session exposes the worker tools and has no operator or other role
> connection enabled. Call `get_evolution_worker_skill` with
> `expected_sha256` set to **[expected SHA-256]**. Read the returned skill
> and call `list_evolution_work` without claiming work. Reply with the
> connection, role, worker ID, observed skill version and SHA-256, and any
> visible in-flight batch work IDs and attempts. Report anything you cannot
> verify. An empty list does not establish that earlier unbatched leases ended.
> Stop after this check. When work is authorized again, follow each
> assignment's pinned specification, result schema and skill rather than
> replacing them with these current onboarding instructions.

### Optional direct dispatch for Codex desktop chats

After verifying the upgrade, test one fictional batch with the existing
proposer and reviewer roles in disposable sessions. Use this option when the
coordinator has authorized access to the client tools for following up in
existing chats and waiting for their turns, such as
`send_message_to_thread` and `wait_threads`.

1. Verify each chat's connection, role and worker ID. Read the sealed batch
   and send one eligible work ID to an idle chat with the matching role.
   Keep one active dispatch per chat and record which work ID it received.
2. Wait for the turn to finish or need attention. Reconcile the result using
   the Gizmo receipt and `get_evolution_batch`. If delivery is ambiguous or
   the chat needs approval, check the outstanding dispatch before sending
   another prompt. A completed desktop turn alone does not advance the batch.
3. Dispatch the next eligible work ID after Gizmo confirms readiness.
   Stop when the batch reaches its outcome, has a blocker, or has no eligible
   work. Contract activation still goes through the operator profile.

An active coordinator can start the next stage as soon as work is ready.
Initial admissions still need a caller or a separate wake-up mechanism when
all chats are idle. Keep a slower coordinator check for missed dispatches or
expired leases if approved. Changing a live schedule is a separate rollout
decision after the pilot.

## Entry points and authority

- An operator calls `request_claim_repair` for one claim, identifying why it is
  suspect. Optional source bindings authorize additional exact intervals, such
  as the neighboring line needed to fix an off-by-one citation.
- `review_domain_change(approve=false, repair_claim_ids=[...])` rejects the
  candidate and queues repairs for the explicitly identified faulty claims.
  Rejecting a schema without that field does not label all its facts incorrect.
- A queued `claim-reconcile` result with disposition `contradicted` automatically
  queues repair proposals for its unprotected claims. The result remains
  agent-reported until the separate review step; it never edits facts directly.

A normal `--evolution-worker-id proposer` connection can lease `claim-repair`
work. It receives the pinned claim version, reason, authorized original evidence
and output schema. It proposes `replace`, `no_change`, or `blocked`. A replacement
can repair subject attribution, predicate, value, source locator and effective
dates within the assigned evidence. Missing outside evidence is a blocker, not
permission to browse arbitrary sources or expand authority.

A separately configured connection with `--evolution-worker-id reviewer
--repair-reviewer` handles only `repair-review` work. Ordinary workers cannot
claim that work or submit its results, even using the same worker ID. The proposer
ID cannot review its own proposal. Reviewer approval can apply the exact bounded
proposal; it does not grant contract promotion, identity merging, general writes
or access to protected correction APIs. Only the operator configures this flag.
Use a separate reviewer session as well: different IDs enforce role separation,
but cannot attest that two IDs represent different models or independent thought.

```sh
# Connect these profiles separately to a compatible MCP client.
gizmo-core --workspace /path/to/workspace --evolution-worker-id proposer serve
gizmo-core --workspace /path/to/workspace --evolution-worker-id reviewer --repair-reviewer serve
```

These commands start tool servers, not paid model calls, scheduled agents or a
service deployment. Configure the new runtime explicitly; an existing live MCP
connector is not upgraded by changing this repository.

## Validation, preservation and recovery

At application, the server rechecks the claim version, original source state,
entity references, assigned locator bounds and reviewer citations. Approval must
cover every replacement span. The claim keeps its ID and gains a new immutable
version. Old values, attribution, sources and original authors remain in history;
new source authorship and agent contributor/reviewer provenance remain distinct.
The result remains derived knowledge. Protected user corrections never enter the
automatic repair path and cannot be overwritten by stale approval.

Application and its receipt commit together. An exact retry after a lost
acknowledgment recovers the original result. Contract reevaluation/nomination
runs after a changed claim; contract promotion still requires separate authority.
A mistaken rejection may end as reviewed `no_change`, without forcing approval
of the rejected domain contract.

A rejected proposal gets durable feedback and at most one further proposal round
(two total). Lease attempts remain bounded by the existing five-attempt limit.
Blocked work requires explicit operator requeue, which checks the same pins;
changed evidence requires a newly scoped repair. Exhausted cases do not silently
restart when the same request is repeated. `list_claim_repairs` exposes lifecycle
receipts without retained source or proposal bodies.

`rollback_claim_repair` is an operator-only compensating version. It restores the
preceding claim only if no later claim writes would be lost and its evidence is
still available. It never erases history. A contract rollback does not undo a
claim repair; these are separate operations.

Creating repair work records evolution storage format 4. Earlier runtimes reject
that format. Ordinary dev8 writes preserve formats at least 3 and never downgrade
a format-4 store. Use a pre-upgrade backup for binary rollback; all current
validation uses disposable fictional workspaces, not live workspace migration.

## Worker skill and session strategy

The portable [worker skill](skills/gizmo-worker/SKILL.md) ships in the repo,
wheel and standalone package. `get_evolution_worker_skill` returns its content,
version and SHA-256 through MCP. Clients may save it locally if their skill
surface supports that. Each new job pins its skill bytes and digest; an updated
local copy does not replace instructions for an already queued job. Legacy jobs
without a skill remain supported. The native adapter places the pinned skill
before changing assignment state and avoids duplicating its body in the payload.

Start with bounded reusable proposer sessions grouped by workspace and related
work, plus separate reviewer sessions. Reuse vocabulary and operating guidance;
reload source evidence and versions for every job. Durable checkpoints remain the
handoff mechanism when sessions expire or workers change. A skill improves
consistency in principle, but neither usefulness nor token savings is established
by these deterministic tests. A saved skill is not a scheduler or an always-on
worker, and an MCP server cannot force a client to install or invoke it.

Prompt caching concerns reusable prompt prefixes. Fresh sessions need not imply
cold caches; persistent sessions need not imply cheaper total execution. API
cache behavior also does not establish subscription quota discounts. See the
[OpenAI caching guide](https://developers.openai.com/api/docs/guides/prompt-caching)
and [Anthropic caching guide](https://platform.claude.com/docs/en/build-with-claude/prompt-caching).

Before a native comparison, pin every provider/model/effort and small budget.
Compare fresh versus reused proposer sessions crossed with skill present versus
absent (four conditions), with matched sources and independent reviewer sessions.
Record useful repairs, incorrect repairs, missed repairs, protected-correction
violations, latency, cached/uncached input, output, retries and actual billed or
subscription usage when observable. Mark unreported usage unknown. Include stale
context and a later worker handoff, not only an easy same-session sequence. No
native comparison has run and no subscription savings are claimed. The legacy
CLI adapter still lacks full strict model/budget enforcement; do not launch its
implicit-default path as a newly registered benchmark.

## Sealed evolution batches

An authorized operator can call `enqueue_evolution_batch` with an opaque
operation ID, one domain, the expected evolution revision, and one to five
new root assignments. Each root specifies `work_type` (`claim-extract` or
`claim-reconcile`), pinned `sources`, and, for reconciliation, `claim_ids`.
Previously admitted assignments keep their original IDs and history. Open a
batch after settling existing unfinished work in its domain.

Use `get_evolution_batch(domain, batch_id)` to inspect membership, attempts,
repair blockers, candidate lineage, and the next action. Omit `batch_id` to
look up the active batch. Workers use the usual lease calls. The
`list_evolution_work` response reports the worker's live batch leases in
`in_flight`; the same worker ID can resume its checkpoint, or a worker can
claim an expired lease with a new attempt. Recover a lost response by
replaying the exact operation and original operation ID.

While the batch is active, individual root admission and subsequent batches
in that domain are deferred. Drafts and evaluation wait for settled roots
and any required independently reviewed repairs. Manual source and claim
corrections can still occur; source and claim fingerprints fence stale drafts
and approvals. An operator can approve the current evaluated candidate if no
model gaps remain. The batch also closes when the existing contract already
covers all current claims and there are no source gaps. For unresolved
evidence or exhausted attempts, an operator may use `close_evolution_batch`
to abandon the batch, recording a reason and fencing its unfinished work.
Required root and repair pins are rechecked before draft, evaluation and
completion, including authorized context that was not selected as a claim
citation. Source changes can require explicit operator abandonment. A later
batch can admit a cancelled root under a fresh work ID, linked to the previous
attempt. Successfully completed roots remain deduplicated. Historical receipts
and claims stay accessible under existing permissions. No batch automatically
grants execution authority or invokes a scheduler.

Range values can retain their original nested keys, numeric bounds, units
and qualifiers. A newer drafting assignment can declare a closed object field
with one nested level and optional `ordered_bounds` that names its two
required numeric fields in lower/upper order. The projected value stays
unchanged. Unsupported shapes require an explicit blocker or source-grounded
repair. If an older pinned assignment cannot express a nested value,
`nominate_domain` can supersede it with a new assignment without rewriting
the earlier specification. Shape checks do not establish semantic support.

### Scoped extraction evidence

An extraction root can name an existing `subject_entity` to associate claims
from several documents with the same cohort. Supply distinct handles for
distinct cohorts. `query_domain` supports exact entity labels or aliases and
explicit subject IDs. Ambiguous aliases return choices for clarification.
The document and its exact citation remain attached to each claim.

Add up to four `context_sources` for the same document revision when a date
or other qualification needs evidence outside the assigned fact span.
Context is restricted to 16 lines and 4,000 characters in total. Workers
receive fact spans and context separately. An optional `claim_date` can keep
a month and day with an unknown year, or report a supported full date. Missing
or conflicting context stays explicit.

An operator can supply up to 64 `coverage_targets` with descriptions and
pinned fact spans. Workers report covered, intentionally excluded or
unresolved targets. `get_extraction_coverage(work_id)` also identifies
declared targets that were omitted and reports current source availability.
This measures coverage of the supplied inventory. Independent semantic
review and schema validity are separate, and the coverage report alone does
not automatically approve or block a batch.
