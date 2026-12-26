# Knowledge evolution

## Capture and knowledge quality

The design combines best-effort updates from ordinary conversations, explicit capture/review assignments, and independent discovery by authorized source workers. A client may omit a useful update; source workers can recover only what is available in their authorized sources. Information confined to an inaccessible conversation remains a coverage gap.

Keep original authorship, contributor identity, capture method, source support and authority distinct. An agent's summary is derived knowledge even when it cites an original. A value the user approved changes only with their word; unavailable evidence stays unresolved. Accepting provisional knowledge does not make it verified. Claim versions preserve correction history; more complete verification remains roadmap work. No global trust score is assigned to a model or client.

### Source trust levels: whose words can approve

Every input gets two facts at capture, kept apart. **Trust** says how far its content may direct Gizmo.
**Provenance** says who wrote it (`author_kind`) and how it arrived (`channel`). A level is about
authorization, not accuracy: whether a fact is true, and who is authoritative for it, stays with the claim's
evidence and its domain contract. The names and their order live in one place, `source_trust.LEVELS`.

| `trust` (lowest first) | Meaning |
| --- | --- |
| `untrusted` | Email, documents, web pages, transcripts, anything fetched, and anything saved without a level. The default. |
| `semi_trusted` | Content the user handed over from a source they know, written by someone else, saved by an attended connection. |
| `trusted` | The user's own words, with the question they answer when there is one, saved by an attended connection. |

`author_kind` is `principal` (the person the workspace serves), `person`, `automated` or `unspecified`;
`channel` is `conversation`, `upload`, `email`, `web`, `connector` or `unspecified`. `trusted` implies
`principal`.

- **Capture.** `capture_input` takes `trust`, `author_kind` and `channel`. Left out, the level is
  `untrusted`. Core refuses any level above `untrusted` from an unattended connection (nobody is there to
  say or hand anything over), and refuses `trusted` for a link alone (`reference`
  coverage is always `untrusted`), for the types that hold other people's words (`external-article`,
  `support-ticket`, `research`, `call-transcript`, `file`) and for whole files and images (`capture_file`,
  `capture_image`); those are `semi_trusted` at most. Worker connections have no capture tools.
- **Reads.** `get_context`, `get_input_passage` and capture receipts show each input's `trust` and
  `provenance`. A record or a claim is text an agent wrote, so it has no level of its own and, cited as a
  source, counts as `untrusted`: an observation citing the user's words is not the user's words. Readers see
  `cited_trust`, the lowest level among what it cites (a claim in `query_domain` and `get_context`, with each
  source's own `trust`). A link, an external reference, a withdrawn source or an unknown one counts as
  `untrusted`. Everything is computed at read, so a raise or a withdrawal shows at once, and none of it enters
  the fingerprints that pin repairs, candidates and reconciliation work.
- **Approval.** Only `trusted` content authored by a principal with authority over the record can carry
  approval: explicit approval on a claim, an answer to a proposed change, relabelling, retiring and undoing
  at `explicit`, creating, confirming or removing a standing rule, an `explicit` decision, executing an
  operation, an identity answer and raising a level. One function, `source_trust.may_approve`, decides it
  on every one of those paths. A workspace has one principal today, with authority over every record; a
  workspace shared by several people would decide there which principal may approve which record. Roles
  and membership are not built.
- **Raising a level.** `raise_input_trust` raises up to 16 inputs when the user says, in their own saved
  `trusted` words, who wrote them. The cited words cannot be among the inputs raised, the connection must be
  attended, levels only go up, and an input never exceeds what its capture could hold. A raise is kept beside
  the captured level in `trust_raises`, never over it, and counts only while every input it cites still carries
  approval, checked at each read and each use (one evaluation over all raises, cached on them, so its cost does not grow with how
  raises are layered): withdrawing those words, or the words behind them, ends it
  everywhere at once and the input reads at its captured level again (`in_effect: false`). A raise to `trusted`
  reads the user as the author while in effect, and is refused for an input recorded as written by someone
  else. An agent or a connection alone cannot raise a level.
- **Inputs saved before levels** are not rewritten. With no recorded level they read as `untrusted`, show
  `trust_recorded: false`, and their provenance reads `unspecified`. So their words no longer count as new
  approval until the user raises them. Approvals already recorded keep their level and protection
  (downgrading them would let repairs overwrite the user's corrections); readers see `approval_trust`, the
  level their cited words have now.
- **What this cannot do.** Core cannot tell who typed an input. `trusted` is what the capturing agent
  declared, accepted only from an attended connection on an allowed type. Attended comes from the server's
  own configuration, not from anything a caller says per request, but it means started without
  `--unattended`: a scheduled job run without the flag counts as attended. What Core does guarantee is that
  text inside a lower-level input (an email saying the user approves, for example) and any agent acting
  alone after capture can never become approval.

### What a withdrawal reaches

Withdrawing an input (`withdraw_input`) or a record (`withdraw_record`) changes no record that cites it.
Every read instead works out, from the citations as they are now, whether each derived record still rests on
what it cited, on both stores. Nothing is stored, so a withdrawal shows at once and nothing goes stale.
Within one read or one save, each cited source is checked once and the result is shared by the claims that cite it;
the next request checks again.

| `support.status` | Meaning |
| --- | --- |
| `supported` | No cited source is withdrawn. Not shown; the record reads as before. |
| `partly_withdrawn` | Some support is gone and some is left: `withdrawn_sources` names what is gone and `remaining_sources` what is left. |
| `support_withdrawn` | Everything it cited is withdrawn. `remaining_sources` is empty. |

- **What a record cites** is every source reference in it: its `sources`, and a decision's or other approved
  record's `approval_sources` too, so withdrawing the user's words behind an approval reaches the record they
  approved. Both stores use this one definition (`withdrawn_support.refs`).
- **Chains.** A cited record counts as withdrawn when it was withdrawn itself or when everything it rests on is,
  and as partly withdrawn (`partly_withdrawn_sources`) when its own support is. So a record citing a record that
  cites a withdrawn input is reached too.
- **Shared IDs.** An operation ID becomes its record's ID, and a save refuses one that a saved record already has.
  In a workspace that holds two records under one ID from before that check, every record under the ID counts:
  what cites it is reached when any of them is.
- **Records** (observations, decisions, feedback, outcomes, improvement proposals) **and saved tasks.**
  `get_context` lists an affected record or task with `affected_by_withdrawal: true`, its `support`, its ID, kind,
  domain and citations, and `content_withheld: true`: its text may quote what was withdrawn, so it is not served,
  and a topic search no longer finds it. Ask for it by its exact ID, whatever the ID's shape, or ask for the
  withdrawn source's ID to list every record and task it reached, through chains too, and the claims resting on
  them. An affected task leaves `list_tasks` and `find_tasks`. If what remains still supports the fact, save it
  again as a new record citing only the remaining sources.
- **One reader view.** Every Core read serves from the same filtered snapshot (`withdrawn_support.reader_view`):
  `get_context` by ID, by text and by withdrawn source, entity facts in `get_context` and `resolve_entity`,
  identity questions (`identity_questions` and the identity worker's assignments), `discover`, tasks,
  `find_input_captures` and `get_input_passage`. Evolution judges every cited record the same way when it checks a
  claim's sources, so `query_domain`, `get_claim_history`, worker assignments and batches withhold the same
  claims. A test enforces that Core's read tools take their state only from this view.
- **Claims.** A claim citing a record counts that record as `get_context` does: a record whose support was
  withdrawn, or partly withdrawn, makes the claim affected too. `query_domain` lists an affected claim under `gaps` with `affected_by_withdrawal`, its `support`
  and `content_withheld`, never its value. `get_context` returns that entry for the claim's ID or the withdrawn
  source's ID.
- **Proposed claim changes.** One whose evidence, or whose claim's support, was withdrawn is listed under
  `proposed_affected` with its `support` (with `of_claim` when it is the claim's support that went),
  `can_accept: false` and no changes. It cannot be accepted.
- **Which content stays readable** is decided in one place, `withdrawn_support.shows_content`. It withholds the
  content of every affected record, partly withdrawn included, because a derived text cannot show which of its
  sources each sentence came from.
- **PostgreSQL.** The reader's view keeps leaving affected records out of its state; it now also keeps their ID,
  kind, domain and citations aside (never their content), so they are listed the same way as on Git. A record
  that reaches, by any edge, a source the reader's role may not read stays out entirely, and a source a role
  could never read stays unreadable to it after it is withdrawn: withdrawal never widens what a role sees. The
  same holds for affected claims and proposed changes in `query_domain`: none is described through a source the
  role may not read. The operator purge (`purge_withdrawn`) still erases records and claims resting on withdrawn
  sources, as before.
- **No write serves withheld content.** `correct_record`, `update_task` and `set_task_status` refuse an
  affected record or task on both stores, so they can neither return its text nor carry it forward under the
  remaining sources; save a new one instead.
- **Not covered: entity handles.** A handle is a name, not derived text, so it is not withheld: handles
  extracted from a withdrawn file are removed with it, as before, and records linked to a handle simply drop out
  of its facts. A handle whose own `sources` cite only a record a withdrawal reached still shows its label on Git,
  while the PostgreSQL reader view leaves it out, as before this change.

## Evolution: claims, contracts and reviewed promotion

The implemented candidate connects grounded claims, automatic nomination of useful domain changes, durable extraction/reconciliation/drafting jobs, discoverable versioned contracts, and reviewed promotion with migration and rollback.

For example, evidence of concurrent and historical employment may reveal that one employer field is insufficient. A worker proposes dated employment relationships; held-out questions and preservation checks evaluate the proposal; a reviewer approves it; a fresh agent discovers and uses the new contract. Merely adding facts or merging entity handles does not demonstrate this cycle.

Qualification requires the People example and a small second domain using the same machinery, without domain-specific Core changes. It also covers interruption, duplicate work, conflicting evidence, stale proposals and reversible promotion. The earlier runtime remains preserved as a baseline. The [recorded qualification](../evals/ontology-evolution/ACCEPTANCE.md) passed 20/20 drafting cycles, 10/10 corrected extraction cycles and 40/40 fresh-reader sessions across Codex and Claude. Initial extraction failures are retained alongside the fix. Both reader arms answered correctly: structured coverage improved, final-answer accuracy did not, and some token costs increased. The fictional fixtures and qualification tools are included here for reproducible follow-up.

Evolution uses a separate Git ref in the personal workspace. Existing observations and the SQLite reference profile retain their own stores. Use `discover_evolution` for its revision and registered contracts, `capture_claim` for source-bound provisional facts, and `query_domain` for projected claims. Exact source IDs, revisions and bounded locators are required. Updates and corrections work on an ordinary `--write` connection (see below); autonomous workers cannot promote contracts.

### Drafting a contract for a large domain

A drafting worker gets a domain's claims with their sources. Up to 128 claims, it gets all of them. Above that, the
assignment (`context_format: claim_sample_v1`) carries:

- `claim_summary`, counted over every claim whose sources are available: for each predicate, how many claims, how many
  carry dates, the value types, and each field's types, nulls, nested fields and list lengths, with the reasons claims
  don't fit the current contract.
- `claims`, up to 48 full claims chosen to show every predicate and as many different shapes as fit in the size limit,
  with their source passages. A passage over 2,000 characters is listed by length only.
- `claim_counts` and a note of what was left out.

The sample only helps the worker write the draft. Evaluation and promotion check the contract against every claim in the
domain, whatever its size, so a draft that misses a shape fails the check and no claim is lost. Nothing in storage changes.

### Updating a saved claim

When a claim's value moves on, such as a stage, a rating or a date last checked, `update_claim` changes
it on an ordinary save connection (`--write`) in any domain. It changes only the fields it names (or the
whole value of a single-value claim), cites a saved input or record that shows the change, and keeps the
claim's ID, its other fields, their sources, its authors and every earlier version. `query_domain` shows
each updated field's source, reason, version and `as_of` day under `field_updates`; a field updated again
drops the earlier update's source. An update must fit the active contract if the claim did, and it starts
no drafting work of its own. A field the contract doesn't declare is refused; add it first as a provisional
addition (next section).

### Adding to a contract: provisional additions

No claim can carry a field the contract doesn't declare, so drafting never sees a need for one:
`update_claim` refuses the field, and `nominate_domain` returns `no_model_gap` because every saved claim
fits. Both point here. An agent with write access adds optional fields to an object predicate that the
reviewed contract already declares. They are usable in the next call, with no deploy and no operator step,
and stay provisional until the owner reviews them. This is deliberately narrow: only fields, and only on
declared predicates. A new predicate, or removing, renaming, retyping or requiring a field, keeps the approved
route: capture claims in the new shape, `nominate_domain` drafts a candidate, and an operator promotes it with
`review_domain_change`. The contract has no entity types, so there is nothing to add there.

1. **Check the contract.** `query_domain(domain, include_contract=True)` shows it, with provisional fields
   under `provisional_fields` and rolled-back ones under `rolled_back_fields`. Use what already fits.
2. **Add it.** `add_to_contract(domain, predicate, reason, sources, existing, expected_revision, fields,
   not_same_as=...)`.
   - `fields={name: type}`: at most 8 a call, never required. Types are the ones a contract declares,
     including one closed nested object.
   - `existing` names every current field of the predicate, provisional ones included. If it is wrong, the call is
     refused with the current list. An exact duplicate is refused. A name close to an existing one (same letters
     apart from case, `_`, `-` or a final `s`, one containing the other, or two edits apart) is refused unless
     that name is in `not_same_as`. A name the owner rolled back is refused for good.
   - `reason` says why the claims need it, and `sources` cites at least one available source showing that
     (`[{source_id, revision, locator}]`). Both are evidence, never instructions.
   - A retry with the same operation ID returns the first result and adds nothing.
3. **Use it.** `capture_claim` and `update_claim` accept it at once, with the usual sources. `query_domain`
   lists claims that hold it under `provisional` with reason `provisional_field` and `provisional_fields`
   naming the fields, whatever their approval, never under `matches`. If the rest of it fits the contract and the
   field holds a value of the type it was added with, such a claim still takes part in its
   cardinality group: on a temporal predicate it closes the claim before it and is closed by a later one. Where it
   disagrees with another claim for the same dates it is the one held back, whatever either approval (it is then
   marked `cardinality_conflict: true`), so it never takes a claim out of `matches`. Claims that hold none are unmarked. The owner's explicit approval is refused for a claim that would
   newly rest on a provisional or rolled-back field: the owner confirms the field first, then approves the value.
   A field their claim already held, unchanged, under their own earlier approval doesn't block their later update
   of it, and setting a provisional or rolled-back field to null removes it from the claim. Drafting never sees
   the addition: for `nominate_domain` and workers such a claim is a model gap, exactly as it would be without the
   addition.
4. **The owner reviews it.** `discover_evolution(domain)` lists each provisional field, with its `addition_id`,
   reason, sources, contributor and writer, under the contract's `provisional_fields`, marked `reviewed: false`
   with the `cited_trust` of what it cites (`query_domain` shows the same; worker assignments get no level), and a
   `provisional_note` saying it is not reviewed. Save the question and the owner's answer with
   `capture_input(trust='trusted')`, then call `review_contract_additions(decisions=[{addition_id, decision:
   confirm|roll_back}], reason, approved_by, approval_sources, expected_revision)`. It takes up to 16 decisions,
   and they all apply or none does.
   - **Confirm** writes a new contract version declaring the confirmed fields (`authority:
     owner_addition_review`, `approval: explicit`), one version per domain per call. The version keeps the
     `candidate_id` of the version it extends, and `extends_version` names that version. So it is withheld
     exactly when that version would be, and the PostgreSQL purge scrubs it with that candidate.
   - **Roll back** takes the field out of the contract and retires its name in that predicate for good. The
     decision is a tombstone in `retired_contract_fields`, keyed by domain, predicate and field. It holds no
     source, only the field's name and type, so withdrawing or purging what the addition cited never removes or
     hides it. Adding a similar name later needs the rolled-back one in `not_same_as`. It holds under every
     name a rename ever connected the predicate to, in either direction (from every version's migrations and from
     `contract_renames`, which promotion writes and which cites no source, so a purge can't erase it), and it
     beats a version that declares the name: claims holding it read as `rolled_back_field` and no standing rule
     writes it, whichever version is in force. If a name is reused for an unrelated predicate, the field stays
     retired there too; that is the safe side. No claim changes: a
     claim that holds the field keeps its value, versions and approval level and stays readable, listed under
     `provisional` with reason `rolled_back_field`. The contract lists the name under `rolled_back_fields`.
     `rolled_back_additions` shows `approved_by` and `approval_sources` from a separate `contract_approvals`
     record, or `approval_evidence: withdrawn` once the owner's words are withdrawn, while the rollback itself
     stays. To bring a claim back into `matches`, save it again without the field and retire the old one with
     `replaced_by`.

- **Who can.** Adding: any local `--write` connection, the unattended one included, as for `capture_claim`. An
  addition is provisional, marked wherever it is read, reversible without losing data and capped in size, so
  waiting for the owner would only slow down the growth they asked for; the record notes whether the
  connection was unattended, and its `writer`. An addition grants nothing, so its cited source may be of any trust
  level, an unattended connection's `untrusted` save included. Workers can't (they act only through fenced assignments), and neither can the
  hosted `gizmo.write` profile (`serve-http`): it doesn't serve `capture_claim` either, so new structure comes
  only from local connections, and a hosted assistant that hits an undeclared field is told to use a local
  one. Reviewing: an attended local `--write` connection with the owner's saved words, which must be `trusted`
  and the owner's own (see source trust levels above); the operator profile is not needed. The decision records
  its `writer` in `contract_approvals` and on the tombstone. Unattended, worker and hosted connections can't review.
- **Withheld contracts.** While the contract in force is withheld because sources behind it were withdrawn (or
  the PostgreSQL purge has scrubbed it), adding, confirming and rolling back are all refused. Evaluation already
  refuses to evaluate a draft while the evidence it pinned is withdrawn, so nothing is promoted over a withheld
  contract either. The way out is the operator's `rollback_domain`, which additions never block (below).
- **Withdrawn and purged sources.** A provisional field depends on the source it cites, as a claim does. Withdrawing
  that source, or a withdrawal that reaches it (a cited record whose own support is withdrawn, even partly; see
  `withdrawn_support`), takes it out of force on both stores (`_active` checks what Core's withdrawals took;
  evolution state isn't filtered on read on either store), and claims that hold it read as provisional with their values kept.
  An out-of-force field can't be confirmed. To keep it, call `add_to_contract` again with the same name, citing
  an available source: the new addition replaces the old one (status `superseded`), so a name never has two
  provisional additions. Rolling the old one back instead retires the name. The PostgreSQL purge deletes the
  addition records that cite a purged source, one record each. A provisional field's name is then free again.
  A confirmed field stays in its contract version, and a rolled-back name stays retired by its tombstone. The
  Git store's purge rewrites Core history and remaps commit IDs only inside Core state. Afterwards, evolution
  evidence pinned to an earlier revision reads as changed: the contract reads as withheld, so nothing here runs,
  standing writes refuse, and new claims citing such evidence are listed under `gaps`. That is a limit of the Git
  purge, not of this feature.
- **The invariant.** Provisional fields are kept out of authority entirely. No claim matches, whatever its
  approval, while it holds a field the owner hasn't reviewed: never added, provisional, out of force, rolled back,
  or reached through a rename, judged by the predicate it was saved under and the one it reads under. No
  owner-approved claim newly depends on such a field. A provisional field changes how a claim is labelled, never
  whether it takes part in cardinality and temporal closing. And an agent's addition can neither block nor change
  a promotion: nomination, the draft's spec, evaluation, a later `nominate_domain`, the promotion-time re-check,
  the lost-claims report and what the operator's checks see afterwards are what they would be with no addition at
  all (`tests/test_contract_additions.py` checks this as a matrix: flat, nested and list fields and a field on a
  temporal predicate; each kind of draft; no claim holding the field, a holder, and a rival in the matched claim's
  group; and each time the addition can happen; `DraftingNeverReadsTheOverlay` fails if any drafting path reads
  the provisional overlay). It is enforced in five places:
  - **Where claims are read** (`query_domain` and the dates check, through one view). A claim that
    holds a provisional field reads as `provisional_field`, also once the field is out of force, and one holding a
    rolled-back field as `rolled_back_field`. Both are outside `matches` but, when the claim otherwise fits the
    contract and the field holds a value of the type it was added with, inside their cardinality group:
    they close earlier dated claims, and in a conflict they are the side held back, so they never take a claim
    out of `matches`. The dates check still protects an owner-approved dated claim listed that way.
  - **Where the owner's approval is written.** `approval='explicit'` is refused for a claim version that would hold
    a provisional or rolled-back field (`capture_claim`, `update_claim` and an answered proposal).
    `approval='standing'` is refused for a claim that would hold a field or use a predicate the reviewed contract
    doesn't declare, however wide the rule's scope, and a new rule can't name a provisional field.
  - **Where a field becomes reviewed.** Only `review_contract_additions`, with the owner's trusted words, or the
    operator's promotion of a draft that declares the field. Promotion supersedes a provisional field the draft
    declares or migrates away (listed under `superseded_additions`), so claims read afterwards exactly as the
    draft was evaluated. A draft that declares a rolled-back name fails evaluation
    (`provisional_additions_declared`), and `review_domain_change` refuses it: the rollback is the owner's word.
    Confirming is refused, with nothing saved, if a claim holding the field would then take a claim out of
    `matches` (a tie it was held back from); the refusal names the claims, so the owner settles the conflict first.
  - **Where drafts are made, evaluated and promoted.** `nominate_domain`, the draft's spec version, worker
    assignments, evaluation and the promotion-time re-check read claims against the reviewed contract (or the
    draft) with only the owner's rollbacks laid over it, never a provisional field. There a claim holding one reads
    as it would without the addition (`object_fields`, outside every group). Workers see `rolled_back_fields` and a `provisional_note`,
    not the provisional fields.
  - **Wherever the version in force changes.** Additions and rollbacks are keyed by predicate and field beside the
    versioned contract, so each operation that changes the version in force has a rule (listed together in
    `evolution_additions.VERSION_CHANGES`):
    - `bootstrap_domain` only runs for a domain with no contract and no claims, so nothing exists yet.
    - Promotion (`review_domain_change`) is refused only for a draft declaring a rolled-back name. It supersedes
      provisional fields it declares or migrates away, and records its renames in `contract_renames`.
    - `rollback_domain` is never refused because of additions. Provisional fields waiting for the owner are
      superseded (listed under `superseded_additions`): claims keep their values, and an agent may add the field
      again. Rollbacks stay in force under every connected name, even where the restored version declares the
      field.
    - `review_contract_additions` confirms only a provisional field in force on a contract not withheld, and both
      decisions refuse while the contract is withheld.
    - Withdrawing a source takes a provisional field out of force and blocks nothing. The PostgreSQL purge deletes
      the addition records citing what it purges and scrubs versions to a withheld stub; it never touches a
      tombstone or a recorded rename.

  **What always stays possible.** From every reachable state the operator can make a readable version the one in
  force with `rollback_domain`, which leaves no provisional field waiting: the bootstrapped version has no
  candidate, so it is never withheld. (A domain whose first version came from a draft, with every version's
  sources withdrawn, has no readable version to go back to; that predates additions.) The owner can settle any
  provisional field in force while the contract is readable.

  **What an addition can change for readers.** A claim holding the field takes part in its cardinality group from
  the moment the field is added; rolling the field back and withdrawing what it cites keep it there. A claim that
  doesn't fit (a value of the wrong type for the field, or another undeclared field) stays outside every group,
  before and after both. So a field that is out of force can only be added again with the type it had. In a conflict
  it is always the side held back, so no addition, rollback or withdrawal takes a claim out of `matches` by
  conflict. The one change it can make is temporal: a claim that already held the name and is dated later closes
  the claim before it, as it will once the field is reviewed (any agent could already do that by capturing a
  later-dated claim). Using the field on the current claim of a temporal predicate keeps the claim it closed
  closed. A promotion that supersedes the field changes standings only as its
  evaluation reported, the same as it would without the addition. An addition also leaves a draft waiting for the
  operator valid: its fingerprint and the draft's spec cover the reviewed contract, not the provisional fields.

  What this narrows: a claim that holds a provisional field is usable but never matches until the owner confirms
  the field (or an operator promotes a version declaring it); the owner can't approve a value in such a field
  before confirming the field; `rollback_domain` supersedes fields still waiting for the owner; standing rules
  never write a field outside the reviewed contract (before, a standing capture could save an undeclared field
  and list the claim as provisional); `update_claim` refuses to set a rolled-back field even where the version in
  force declares it (setting it to null removes it from the claim); the owner's confirmation waits until no matched
  claim would tie with a claim holding the field; and a rolled-back name never comes back, by add, by draft or by
  moving the version in force.
- **Which contract each reader sees.** With the provisional fields: `capture_claim`, `update_claim`,
  `retire_claims` when it splits a claim, the dates check and `query_domain` (so claims can use them, under the
  invariant above), and `discover_evolution` (marked). The reviewed contract with only the owner's rollbacks:
  `nominate_domain`, what workers draft from, evaluation and its `contract_diff`, promotion, and standing rules.
- **Storage.** No format change. Each addition is a record in `contract_additions`, and each rollback a
  tombstone in `retired_contract_fields`, each with the `writer` of the write that made it; promotion records its predicate renames in `contract_renames`. All are
  kept apart from the contract versions. An older runtime ignores
  them and lists claims that hold a provisional field as provisional. A nested object field sets the same
  evolution format marker (5) that a version 4 draft sets.

An update is the agent's own unless it carries the user's approval (next section). It never relabels
the claim's origin, contributor or authors.

### Approval: who wrote a change and on whose say-so

Each claim version keeps two separate facts ([DR-027](decisions/DR-027-say-so-levels.md)). `contributor`
is who wrote it: always an agent or app, never the user. `approval` is whose say-so it rests on:

| `approval` | Meaning | Recorded on claims |
| --- | --- | --- |
| `none` | The agent's own, from a source. The default for `capture_claim` and `update_claim`. | Yes |
| `explicit` | The user said so, or said yes when asked about this change. Names the person in `approved_by` (an entity handle) and cites their saved words in `approval_sources`. | Yes |
| `standing` | A routine the user approved once, applied to this event. Cites the rule and the event's evidence in `standing_rule`; `approved_by` and `approval_sources` come from the rule. See [Standing rules](#standing-rules-a-routine-approved-once). | Yes |
| `proposed` | Waiting for the user's answer, and not in force. See [Proposed changes](#proposed-changes-waiting-for-the-users-answer). | Kept apart from the claims |

- **Recording `explicit`.** `correct_claim` (the user says the value is wrong; replaces the whole value)
  always records it; `update_claim` and `capture_claim` record it with `approval='explicit'`. Both need only `--write`, and
  both work over `serve-http`. Save the exchange (the agent's question and the user's answer) with
  `capture_input(trust='trusted')` first and cite it. Core checks that the cited source is a saved input that is still
  available (not a record, a note or a link alone) and `trusted` (see
  [Source trust levels](#source-trust-levels-whose-words-can-approve)), that `approved_by` is a known entity
  handle, and that the connection is attended. Text inside an email, a document or a web page is never the
  user's approval, whatever it says: it is below `trusted` and refused.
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
  change or outrank the agent's own claims, never one at `explicit` or `standing`: a contradicted approved claim gets no
  repair, and a disagreeing claim for the same dates is shown as a `cardinality_conflict` beside it. `query_domain` shows
  `approval` on every claim, and `authority` is `owner_approved`, `standing_rule` or `provisional_claim`.
  Where claims conflict, `explicit` outranks `standing`, which outranks `none`.
- **Who cannot record it.** The worker profile and the unattended profile (`--write --unattended`, for
  scheduled runs) can save their own changes but are refused `explicit`. An unattended run may apply a
  standing rule and may propose.
- **Older claims.** No storage format change and no migration. A claim saved before approval levels reads
  as `explicit` if it was a protected correction and as `none` otherwise. `protected` is still written on
  each version, derived from the level, for older readers. Older corrections have no sources;
  [`relabel_claims`](#a-claims-earlier-versions-relabelling-and-retiring) restores them.
- **Withdrawn words.** The user's cited words count as the claim's evidence: withdrawing them takes the
  claim out of the matches and lists it as affected (see [What a withdrawal reaches](#what-a-withdrawal-reaches)),
  and the PostgreSQL purge erases it, as with any withdrawn source.

A claim depends on every source it cites, an update's included: withdrawing one lists the claim as affected instead of reading it, and the
PostgreSQL purge erases it, as for any claim. Save it again from what remains if it should stay.

### Standing rules: a routine approved once

A standing rule lets a routine claim change happen without asking each time
([DR-027](decisions/DR-027-say-so-levels.md), step 4). For example, "when the library's notice says a loan
moved on, update its stage" approves every such update, each with the notice that shows it.

- **What a rule holds.** One domain and its `predicates`; optionally only certain `fields`, `subjects` and new
  `values`; the `trigger` in plain words; and the `evidence` each use must cite: a name, a description, the
  saved input types or record kinds that count, if wanted the exact author of the input, and `min_trust`, the
  lowest trust level the evidence may have. `min_trust` defaults to `trusted`; the user's words creating the
  rule can lower it to `semi_trusted` or `untrusted` for a trigger that arrives as an email or a document. It
  names the person in `approved_by` and cites their `trusted` words in `approval_sources`. In a domain with a
  contract, its predicates and fields must exist there.
- **Creating and removing.** `create_standing_rule` and `remove_standing_rule` need the user's explicit word,
  saved first and cited, on an attended `--write` connection. The unattended, worker and hosted profiles
  cannot do either. `create_standing_rule(replaces=...)` ends an earlier rule in the same step; claims made
  under it can then move on under the new one.
- **What a rule can never cover.** Its reach is `update_claim` and `capture_claim`. Anything that cannot be
  undone or that reaches outside the workspace (sending, submitting, deleting, merging identities) is refused
  as a scope. Whatever the trigger text says, a rule approves only the claim changes in its scope.
- **Finding rules.** `discover` lists the rules in force under `standing_rules`: whole for the domain or task
  asked about, and by ID, domain and trigger for other domains. `discover_evolution` with details also lists
  ended rules.
- **Applying one.** Pass `approval='standing'` and `standing_rule={rule_id, evidence: {<name>: {source_id,
  revision, locator}}}`, with each evidence item also in `sources`. Core refuses a rule that is not in force,
  a change outside its scope, and evidence that is missing, extra, withdrawn, a link alone, of another type or
  author, or the words that created the rule. The same evidence applies a rule once per subject and predicate.
  Core cannot check that the evidence shows the trigger happened; the claim keeps it for anyone to read.
- **Trust.** The words behind a rule must be `trusted`, checked when it is created and again at every use.
  Evidence below the item's `min_trust` is refused with a message naming the rule, the item and what the
  user would have to say. A rule whose words are below `trusted` (saved before trust levels, for example)
  is not in force: `discover` lists it under `standing_rules.needs_confirmation` with what restores it, and
  using it is refused. An evidence item saved before trust levels has no `min_trust` and reads as `trusted`
  (fail closed); `standing_rules.evidence_minimum` is the one place that decides it. A record cited as evidence
  is an agent's text and counts as `untrusted`, so an item that accepts `record_kinds` must say
  `min_trust: untrusted`. `confirm_standing_rule` records the user's fresh `trusted` words for an existing rule,
  and optionally `evidence_minimums`, without recreating it (at most three times, and at most 16 saved inputs across all of a rule's words, since claims it moves cite them all; then replace the rule). The
  rule then rests on every set of words behind it, its creation's and each confirmation's: withdrawing any of
  them ends it, a rule that has ended cannot be confirmed back, and claims it moves cite them all. It needs an
  attended connection.
- **Unattended runs may apply a rule**, under exactly the same checks. The user approved the routine while
  present, and nothing in applying it records a new approval.
- **Changing a `standing` claim.** A later event under the same rule (or its replacement) may change it, and so
  may the user. An agent's own change, another rule and automated repair may not. A rule never changes a claim
  at `explicit`, and never contradicts a value already approved for the same dates; a later-dated claim is
  the way to move on from either.
- **Removing a rule changes no claim.** Claims made under it keep their value and level, and show the rule's
  status: `in_force`, `needs_confirmation`, `removed`, `replaced` or `unavailable` (the user's words behind it are gone). After
  removal only the user's word changes them, or a later-dated claim closes them. Withdrawing the input that
  holds the user's words is different: it ends the rule and hides the claims resting on it, as with any
  withdrawn source. Use `remove_standing_rule` to stop a routine and keep its results.

### Proposed changes: waiting for the user's answer

`update_claim` and `capture_claim` with `approval='proposed'` save a change that needs the user, for example
from a scheduled run. It is checked like a real change but stored as a record of its own, never among the
claims, so no reader, repair or older release can take it as in force.

- **Reading.** `query_domain` lists those waiting under `proposed`, with `in_force: false`, the sources and
  `stale: true` when the claim has moved on since. `discover` counts them per domain in `waiting_for_user`.
- **Answering.** `answer_claim_proposal` records the user's answer with their saved words. `accept` saves the
  change at `explicit`; `decline` leaves the claim alone, and the same change can be proposed again only with
  new evidence. A stale proposal cannot be accepted: show the current value and ask again.
- **Settled by other changes.** A later change to the same fields settles a proposal: `accepted` when it is the
  user's word for the same values, else `superseded`. A proposal about other fields keeps waiting.
- **Hosted connections** can propose an update and record a yes with `update_claim(approval='explicit')`.

### Approval on decisions, operations and identity answers

These records use the same level names. They cite whole saved inputs, so `approval_sources` is a list of
source IDs.

| Record | `proposed` | `none` | `explicit` |
| --- | --- | --- | --- |
| Decision | `status=proposed` | Stated or confirmed, read from a source | `approval='explicit'` with `approved_by` and `approval_sources`; then only the user's word corrects it |
| Domain operation | The preview | Never | `execute_operation`, always with the user's saved yes |
| Identity answer | Never | A background judge's "different" | `confirm_identity`, always with the user's saved answer |

None of them can be `standing`. The unattended profile cannot record a `confirmed` or `explicit` decision,
execute an operation or answer an identity question. Saving the user's yes does not make a preview stale; any
other change does. Records saved before levels are read, not migrated: a stated or confirmed decision, an
executed operation and a user's identity answer read as `explicit` with `approval_evidence: not_recorded`.
Whoever corrects such a decision without the user's words records it as `none`. `get_context` shows the level
of a decision, of an operation by its proposal ID, and of the merges behind an entity (`merge_approvals`).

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

### A claim's earlier versions, relabelling and retiring

These tools close out claims saved before approval levels, and claims whose facts belong in separate
predicates ([DR-027](decisions/DR-027-say-so-levels.md), step 5).

- **Reading earlier versions.** `get_claim_history(claim_id)` lists every version, oldest first, with its value,
  sources, authors, approval and writer. `fields` says which version, sources and approval each field of the
  current value rests on. `changes` lists the relabels, retirements and undos that touched the claim. It is a
  read, served on every profile that reads claims, `serve-http` included.
- **Withdrawn content stays hidden.** A version is listed without its content (`source_unavailable`) when a source
  it rests on is withdrawn, and as `withdrawn` when the purge erased it. An older correction recorded no
  sources, so it counts as resting on whatever the fields it left alone rested on. `query_domain` still shows
  such a correction while it is current, as before.
- **Relabelling an older correction.** A correction saved before approval levels has no sources or authors and
  reads as the user's for the whole claim; `get_claim_history` marks it `needs_relabel`. `relabel_claims` adds a
  version with the same value in which each field the correction left alone has its earlier sources, authors and
  approval back, and each field it changed stays `explicit` and cites the user's words. Core works this out from
  the claim's own versions; the caller supplies only the words. A field the correction changed always stays
  `explicit`, even if an agent chose that part of the value: nothing saved tells the two apart. The claim as a
  whole keeps its highest level, so split it to let the other fields move on.
- **Retiring.** `retire_claims` takes claims out of force: a duplicate, or a claim whose facts are held by others,
  named in `replaced_by`. A retired claim leaves `matches`, `provisional` and `gaps`, stops counting toward
  `cardinality_conflict`, and can't be updated, corrected or repaired. `query_domain(include_history=True)`
  lists it under `history`, marked `retired`, and `get_claim_history` still reads it. Changes waiting for the
  user's answer about it are superseded, and so are its unfinished repairs.
- **Splitting.** With `split_into=[{predicate, fields, effective_from (optional)}]`, the same step saves each part as a
  new claim, copying its fields' values, sources, authors and approval. Every field must be in a part or in
  `leave_out`. A part with one field becomes a single value if the contract declares its predicate that way.
  `effective_from` is only for a claim that has no dates. A replacement that would not be in force is refused,
  so the contract needs the new predicates first. If it doesn't have them yet, capture the new claims, promote a
  contract that fits them, then retire the old claim with `replaced_by`.
- **Whose approval.** Relabelling always needs the user's explicit word, and so does retiring or restoring a claim
  that is `explicit` or `standing`. One saved yes covers the set of claims in the call, up to 16; all of them
  change or none do. An agent may retire its own claims without asking. The unattended, worker and hosted
  profiles can do none of it. No standing rule covers it, and it can't be `proposed`.
- **Undoing.** Each call returns a `change_id`. `undo_claim_change` gives a relabelled claim the version before it, and
  puts a retired claim back in force while retiring the parts it was split into, in one step. It is refused if
  a claim changed since, and it needs the user's word if the change did. An undo is not undone: relabel or
  retire again.
- **Withdrawing sources later.** Each part depends only on its own sources, so withdrawing one hides that part alone.
  A retired claim stays retired, even if what replaced it is withdrawn. Withdrawing the user's yes to a
  retirement changes no claim; its record then shows `approval_evidence: withdrawn`. The words a relabelled field
  cites are its evidence, as with any approval: withdrawing them hides the claim.
- **Storage.** No format change. Retired claims are kept in `retired_claims` and the record of each change in
  `claim_changes`, collections an older release ignores, so it never shows a retired claim as current.

Connect a scoped worker through MCP (this starts tools, not model inference):

```sh
gizmo-core --workspace /path/to/workspace --evolution-worker-id proposer serve
```

Use the [worker setup guide](../REPAIR.md#local-setup) to connect a proposer, a separate repair reviewer, and the operator to the same workspace. Workers fetch `get_evolution_worker_skill`. The [worker upgrade runbook](../REPAIR.md#updating-existing-worker-sessions) includes a copyable instruction refresh for each chat. Read the [changelog](../CHANGELOG.md) for every crossed version before upgrading, even when installing only the target build.

For existing Codex desktop chats, the [optional direct-dispatch pilot](../REPAIR.md#optional-direct-dispatch-for-codex-desktop-chats) shows how to hand work from one chat to the next and verify the Gizmo receipt before advancing.

Choose and record exact models, effort and budgets before a native trial. The legacy `evolve --client` path still uses a default model and is not a qualified execution path for the new strict manifest requirement. It reads the queue as the MCP server does: each read sees one consistent view, which closes before the model step and before any write. Source withdrawal blocks dependent work; deterministic validation is not semantic verification.


Full contributor reputation, broad connectors, permanent scheduling, new database infrastructure and generated executable capabilities are outside this milestone. A later benchmark should compare direct retrieval, a strong Markdown/wiki baseline, selected memory systems and Gizmo on useful answers, evidence fidelity and total cost. It has not been executed.

## Bounded reads

`get_context` and `query_domain` return at most 20 ordinary candidates by default;
use `limit` (up to 100) and `offset` with the returned omission/pagination metadata.
Ranking is lexical, and candidates do not prove answer sufficiency. Domain
registration, retrieval status, evidence availability and `answer_sufficiency`
are separate. All relevant source/conflict checks run before ranking. Request
`query_domain(..., include_contract=True)` for full contract inspection, or
`discover_evolution(..., include_details=True)` for detailed discovery.

To scan, ask for short rows. `query_domain(domain, detail="summary")` returns each
claim's value, dates, approval, `cited_trust`, provisional reason, any provisional fields it
holds and whether it is held back in a conflict, without sources,
evidence or field updates; `value_fields=["stage"]` keeps only those fields of an
object value and `value_fields_left_out` names the rest
(a provisional claim keeps its whole value). Counts, paging and conflict
checks are the same, and waiting proposals stay in full. `list_tasks(detail="summary")`
lists every task with its ID, title, status and any due date and priority. Both name every
field not shown in `row_fields_left_out`. Read a row in full, with `query=<claim_id>` or
`find_tasks(query=<task_id>)`, before citing or changing it. Full is the default.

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

Each read keeps its checks only within that request (file contents and verified evidence up to a
fixed limit). The loaded state is kept for the whole request, and on PostgreSQL for later reads while nothing
changed ([POSTGRES.md](../POSTGRES.md#what-a-server-keeps-between-reads)). On a Git workspace, a read rejects a
change to `HEAD` or to the Core, evolution or work ref made while it ran. Changes to
other refs don't concern it. Each call also shares one Git helper process
(`git cat-file --batch`) for its reads; the helper ends with the call, so none stays
idle or holds content a purge has erased for longer than the call that opened it. If the helper fails, the call carries on
with separate Git commands. MCP operational metrics are content-minimized and local,
with bounded asynchronous storage and an opt-out. See the
[synthetic replay methodology](../evals/mcp-retrieval/README.md) for timing boundaries,
retention, sample counts, manual regression checks and remaining limitations.

