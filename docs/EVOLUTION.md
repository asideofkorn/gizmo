# Knowledge evolution

## Capture and knowledge quality

The design combines best-effort updates from ordinary conversations, explicit capture/review assignments, and independent discovery by authorized source workers. A client may omit a useful update; source workers can recover only what is available in their authorized sources. Information confined to an inaccessible conversation remains a coverage gap.

Keep original authorship, contributor identity, capture method, source support and authority distinct. An agent's summary is derived knowledge even when it cites an original. A value the user approved changes only with their word; unavailable evidence stays unresolved. Accepting provisional knowledge does not make it verified. Claim versions preserve correction history; more complete verification remains roadmap work. No global trust score is assigned to a model or client.

## Evolution: claims, contracts and reviewed promotion

The implemented candidate connects grounded claims, automatic nomination of useful domain changes, durable extraction/reconciliation/drafting jobs, discoverable versioned contracts, and reviewed promotion with migration and rollback.

For example, evidence of concurrent and historical employment may reveal that one employer field is insufficient. A worker proposes dated employment relationships; held-out questions and preservation checks evaluate the proposal; a reviewer approves it; a fresh agent discovers and uses the new contract. Merely adding facts or merging entity handles does not demonstrate this cycle.

Qualification requires the People example and a small second domain using the same machinery, without domain-specific Core changes. It also covers interruption, duplicate work, conflicting evidence, stale proposals and reversible promotion. The earlier runtime remains preserved as a baseline. The [recorded qualification](../evals/ontology-evolution/ACCEPTANCE.md) passed 20/20 drafting cycles, 10/10 corrected extraction cycles and 40/40 fresh-reader sessions across Codex and Claude. Initial extraction failures are retained alongside the fix. Both reader arms answered correctly: structured coverage improved, final-answer accuracy did not, and some token costs increased. The fictional fixtures and qualification tools are included here for reproducible follow-up.

Evolution uses a separate Git ref in the personal workspace. Existing observations and the SQLite reference profile retain their own stores. Use `discover_evolution` for its revision and registered contracts, `capture_claim` for source-bound provisional facts, and `query_domain` for projected claims. Exact source IDs, revisions and bounded locators are required. Updates and corrections work on an ordinary `--write` connection (see below); autonomous workers cannot promote contracts.

### Updating a saved claim

When a claim's value moves on, such as a stage, a rating or a date last checked, `update_claim` changes
it on an ordinary save connection (`--write`) in any domain. It changes only the fields it names (or the
whole value of a single-value claim), cites a saved input or record that shows the change, and keeps the
claim's ID, its other fields, their sources, its authors and every earlier version. `query_domain` shows
each updated field's source, reason, version and `as_of` day under `field_updates`; a field updated again
drops the earlier update's source. An update must fit the active contract if the claim did, and it starts
no drafting work of its own.

An update is the agent's own unless it carries the user's approval (next section). It never relabels
the claim's origin, contributor or authors.

### Approval: who wrote a change and on whose say-so

Each claim version keeps two separate facts ([DR-027](decisions/DR-027-say-so-levels.md)). `contributor`
is who wrote it: always an agent or app, never the user. `approval` is whose say-so it rests on:

| `approval` | Meaning | Recorded on claims |
| --- | --- | --- |
| `none` | The agent's own, from a source. The default for `capture_claim` and `update_claim`. | Yes |
| `explicit` | The user said so, or said yes when asked about this change. Names the person in `approved_by` (an entity handle) and cites their saved words in `approval_sources`. | Yes |
| `standing` | A routine the user approved once. | Refused until standing rules are stored (step 4) |
| `proposed` | Waiting for the user's answer. | Refused until step 4 |

- **Recording `explicit`.** `correct_claim` (the user says the value is wrong; replaces the whole value)
  always records it; `update_claim` and `capture_claim` record it with `approval='explicit'`. Both need only `--write`, and
  both work over `serve-http`. Save the exchange (the agent's question and the user's answer) with
  `capture_input` first and cite it. Core checks that the cited source is a saved input that is still
  available (not a record, a note or a link alone), that `approved_by` is a known entity handle, and that
  the connection is attended. It records the input's author and the app that saved it but cannot tell
  whose words an input holds. Text inside an email, a document or a web page is never the user's
  approval, whatever it says.
- **A claim at `explicit` changes only with the user's word.** Any change to it must itself carry
  `explicit` approval with cited words; an agent's own change is refused with a message saying what to
  cite. For a fact that changes over time without the user's word, capture a separate claim with its own
  dates: for a `temporal` predicate, a later-dated claim closes the approved one (see
  [Dated claims](#dated-claims-a-later-claim-closes-an-earlier-one)).
- **Approval covers what the user said.** `update_claim` with `approval='explicit'` covers only the
  fields it changes; `correct_claim` covers the whole value the user stated. `field_updates` records each
  field's `approval` (with `approved_by` and `approval_sources`). One level applies to the whole claim, so a
  claim the user approved in part is held as a whole; split facts that change at different rates into
  separate predicates.
- **A correction keeps history.** It keeps the claim's `sources` (adding the user's words), its
  `original_authors`, `origin` and earlier versions, records `capture_method: correction`, and asks for a
  model review of the contract, which it need not fit. The earlier sources stay listed but no longer
  support the corrected value: withdrawing one leaves the correction in place, and a claim whose source was
  withdrawn can still be corrected. In general a claim depends only on the sources that still support one
  of its fields, and on the user's words if it rests on them.
- **Automated work.** Repairs, workers, batch reconciliation and `query_domain`'s conflict handling may
  change or outrank the agent's own claims, never one at `explicit`: a contradicted approved claim gets no
  repair, and a disagreeing claim for the same dates is shown as a `cardinality_conflict` beside it. `query_domain` shows
  `approval` on every claim, and `authority` is `owner_approved` or `provisional_claim`.
- **Who cannot record it.** The worker profile and the unattended profile (`--write --unattended`, for
  scheduled runs) can save their own changes but are refused `explicit`.
- **Older claims.** No storage format change and no migration. A claim saved before approval levels reads
  as `explicit` if it was a protected correction and as `none` otherwise. `protected` is still written on
  each version, derived from the level, for older readers. Older corrections have no sources; relabelling
  them is step 5.
- **Withdrawn words.** The user's cited words count as the claim's evidence: withdrawing them hides the
  claim, and the PostgreSQL purge erases it, as with any withdrawn source.

A claim depends on every source it cites, an update's included: withdrawing one hides the claim, and the
PostgreSQL purge erases it, as for any claim. Save it again from what remains if it should stay.

### Dated claims: a later claim closes an earlier one

For a predicate the contract marks `temporal` with cardinality `one`, claims on the same subject form a
timeline ([DR-027](decisions/DR-027-say-so-levels.md), step 3). A claim with an `effective_from` and no
`effective_to` ends when the next later-dated claim starts. Record a later event, such as a status or a role
that moved on from a known day, as a new claim with `effective_from` set to that day; don't edit the earlier
claim's end date.

- **What readers see.** `query_domain` lists the current claim under `matches`. A closed claim carries
  `closed_on` (the later claim's start, the first day it no longer holds) and `closed_by` (the later claim's
  ID), keeps its stored `effective_to` (empty), and is left out of `matches` unless `at` asks for a day it
  covered. `at=YYYY-MM-DD` returns what held that day, closed claims included. `include_history=True` lists
  every closed claim under `history`, paged like the other lists; `total_counts.history` always counts them.
  Neither claim is provisional because of the close.
- **Worked out when read.** Nothing is stored on the earlier claim. If the later claim is withdrawn, loses
  a source or is changed or rolled back by a repair, the earlier claim is current again on the next read,
  with no leftover end date. No storage format change.
- **What is still a `cardinality_conflict`.** Two different values with the same `effective_from`; an
  earlier claim whose own `effective_to` runs past the later claim's start; and an undated claim beside a
  dated one (it has no start to put before or after anything). An earlier claim that ended before the later
  one starts was never in conflict and stays in `matches` without `closed_by`.
- **Unchanged.** Predicates with cardinality `many` never conflict, so nothing closes there. Predicates not
  marked `temporal` still reject effective dates (`temporal_value`).
- **Approval.** A later-dated claim at any level may close an earlier one, one the user approved included:
  it says nothing about the earlier dates. Nothing below `explicit` may contradict what the user approved
  for a date. `capture_claim` refuses a claim with a different value on the approved claim's start date or
  inside a range the user approved with an end date, saying to use a later date or ask the user. Workers,
  batches and repairs are never refused mid-job: their claim is saved and shown as a `cardinality_conflict`
  beside the approved one, which stays current. A claim the user approved closes anything earlier and
  outranks an agent's claim on the same date.
- **`update_claim` or a new claim.** On a dated claim of a `temporal` predicate, `update_claim` with an
  `as_of` after the claim's `effective_from` is refused with what to capture instead, because updating in
  place would rewrite what the claim said for its earlier dates. Without `as_of`, or with an `as_of` on or
  before its start, an update fixes what the claim said for its own dates. Hosted connections (`serve-http`)
  cannot capture claims, so they are told to use a local connection for a later event.

Connect a scoped worker through MCP (this starts tools, not model inference):

```sh
gizmo-core --workspace /path/to/workspace --evolution-worker-id proposer serve
```

Use the [worker setup guide](../REPAIR.md#local-setup) to connect a proposer, a separate repair reviewer, and the operator to the same workspace. Workers fetch `get_evolution_worker_skill`. The [worker upgrade runbook](../REPAIR.md#updating-existing-worker-sessions) includes a copyable instruction refresh for each chat. Read the [changelog](../CHANGELOG.md) for every crossed version before upgrading, even when installing only the target build.

For existing Codex desktop chats, the [optional direct-dispatch pilot](../REPAIR.md#optional-direct-dispatch-for-codex-desktop-chats) shows how to hand work from one chat to the next and verify the Gizmo receipt before advancing.

Choose and record exact models, effort and budgets before a native trial. The legacy `evolve --client` path still uses a default model and is not a qualified execution path for the new strict manifest requirement. Source withdrawal blocks dependent work; deterministic validation is not semantic verification.


Full contributor reputation, broad connectors, permanent scheduling, new database infrastructure and generated executable capabilities are outside this milestone. A later benchmark should compare direct retrieval, a strong Markdown/wiki baseline, selected memory systems and Gizmo on useful answers, evidence fidelity and total cost. It has not been executed.

## Bounded reads

`get_context` and `query_domain` return at most 20 ordinary candidates by default;
use `limit` (up to 100) and `offset` with the returned omission/pagination metadata.
Ranking is lexical, and candidates do not prove answer sufficiency. Domain
registration, retrieval status, evidence availability and `answer_sufficiency`
are separate. All relevant source/conflict checks run before ranking. Request
`query_domain(..., include_contract=True)` for full contract inspection, or
`discover_evolution(..., include_details=True)` for detailed discovery.

Saved inputs include expansion metadata. Use
`get_input_passage(source_id, revision, start_line, end_line)` for an exact,
revision-checked passage (up to 200 lines and 20,000 characters per call; lines are
1-based and inclusive, anywhere in the source). A range over 200 lines returns its first
200, and a range over 20,000 characters returns the whole lines that fit; both include
`truncated.next_start_line` to continue from. Results retain
source coverage and attribution; changed or withdrawn evidence is rejected.
Full exact-input retrieval remains available. Binary originals use the existing
media operation. A saved recipe without an exact canonical record is labeled
`saved_input_fallback` / `not_established`; unrelated canonical candidates do not
establish that recipe. Historical content does not establish current availability.

Each read caches checks only within that request and rejects concurrent Git-ref
changes before returning. MCP operational metrics are content-minimized and local,
with bounded asynchronous storage and an opt-out. See the
[synthetic replay methodology](../evals/mcp-retrieval/README.md) for timing boundaries,
retention, sample counts, manual regression checks and remaining limitations.

