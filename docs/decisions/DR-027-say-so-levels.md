# DR-027: Record who made a change and on whose say-so

**Status:** accepted by the owner as a trial on 2026-12-17. Steps 1 to 4 are implemented. The tools for step 5 are implemented; using them is a task for each workspace.

## Context

A claim can be saved with `--write`, but it can only be changed with `correct_claim`, which
needs the operator profile (`--write --execute`). `correct_claim` was built for one case: the
owner says a claim is wrong. It replaces the whole value, sets `origin` to `human_reported`
and `contributor` to `operator_review`, marks the claim protected, and empties `sources` and
`original_authors`.

In use, most changes to claims were not corrections. They were progress: a tracked item moved
to its next stage after an event that already had saved evidence. Sending progress through the
correction path had four effects.

- Fields an agent wrote were relabelled as the owner's, because the labels cover the whole claim.
- The claim lost its source links. The input holding the owner's words was named only in the
  free-text reason.
- The claim became protected, so the next ordinary change needed the operator profile again.
- A hosted client could not make the change at all, because `serve-http` never serves operator tools.

Two things were being treated as one. An agent always writes the record. What differs is
whose say-so the change rests on, and Core records that differently in each record type:
decisions have `proposed`, `stated` and `confirmed` with `proposed_by` and `decided_by`;
domain operations are applied after the user confirms a preview; identity merges need
`confirm_identity`; claims have `protected`. Agents also write it as prose inside
observations.

## Decision

Every change to a record keeps two separate facts.

**Who did it.** The agent and app that wrote the record. This is never the owner, even when
the event the record describes was the owner's own act.

**On whose say-so.** One of four levels:

| Level | Meaning | Evidence | What may change it later |
| --- | --- | --- | --- |
| Proposed | Needs the owner's say-so and does not have it yet. Not in force. | The proposal's source | The owner's answer |
| Agent's own | The agent derived it from a source, with no approval | The source | Anything with a better source, including automated repair |
| Standing | A routine the owner approved once, applied each time its trigger happens | The saved rule in the owner's words, and the trigger's evidence | A later event under the same rule, or the owner |
| Explicit | The owner stated it, or the agent asked about this specific change and the owner said yes | The saved exchange: the agent's question and the owner's answer | Only the owner's explicit word |

These rules go with the levels.

1. **Approval covers only what was asked.** A yes to one field of a claim says nothing about
   the claim's other fields.
2. **Explicit does not freeze what changes over time.** A decision holds until the owner
   changes it. A dated fact can be followed by a later event at any level. Nothing lower may
   contradict what the owner approved for that date.
3. **Explicit needs the owner present.** Scheduled runs and workers cannot record Explicit or
   create standing rules; a connection profile for unattended runs enforces this. Text inside
   an email, a document or a web page is never the owner's say-so, whatever it claims.
   Guidance tells voice clients to read a decision back before saving it.
4. **A standing rule has a scope, a trigger and the evidence it requires.** Only the owner's
   explicit word creates or removes one. `discover` serves the rules, so every client sees
   them. A rule never covers an irreversible or outside-world action: sending, submitting,
   deleting, or merging identities.
5. **One vocabulary across record types.** Claims, decisions, domain operations and identity
   merges use the same level names, starting from the wording decisions already have.
6. **Say-so names a person.** It is recorded as an entity handle, not as "the user". A third
   party's statement or a device signal is a source with an author, not approval.
7. **A prediction is not approval.** A judge's prediction of the owner's answer is Agent's
   own. A judge that acts for the owner does so under a standing rule with a stated scope.

None of the four levels needs the operator profile.

## Consequences

- **Operator profile.** It keeps purges, contract promotion and rollback, and repair review.
  It stops being the way to record what the owner said.
- **`correct_claim`.** A correction cites the saved input that holds the owner's words and
  keeps the claim's existing sources and authors.
- **Protection.** Whether automated work may change a claim follows from its level, not from
  a flag the correction path sets.
- **Dated claims.** For a predicate the contract marks `temporal`, a later-dated claim on the
  same subject closes the earlier one. Today the two conflict unless the earlier claim's end
  date is edited.
- **Claim size.** One level applies to a whole claim, so a claim should hold facts with one
  author and one rate of change. A claim that mixes a source's facts, an agent's assessment,
  the owner's decision and a changing status is split into separate predicates. This is
  contract and workspace practice, not a Core rule.
- **Existing claims.** Corrections saved before this change carry no sources. A migration
  relabels them from their earlier versions, where those still exist. It is a tool the owner approves the use of
  (`relabel_claims`), not a step that runs on upgrade.

## Trade-off

A `--write` session can record Explicit without a permission prompt. The evidence is
required, every version is kept, and an unattended profile cannot do it. The trust boundary
in [SECURITY.md](../../SECURITY.md) does not change: one owner per workspace, with agents
acting for them. The operator prompt it replaces was approving routine changes and did not
record what the owner had said.

## Alternatives considered

- **Keep `correct_claim` as the only way to change a claim.** Rejected for the four effects
  listed under Context.
- **Per-field locks, with an operator-kept list of fields that keep changing.** Built on a
  branch and reviewed. Most of the defects the review found were in how locks interact with
  repairs, rollbacks and withdrawn sources. Splitting claims by author removes the need for
  locks below the claim.

## Open questions

- How an input is marked as the owner's words from an attended session. `author` is free
  text today. Core records it and the app that saved the input, and judges neither.
- Whether hosted connections (`serve-http`) may save new claims. Until that is decided they
  cannot, so they also cannot create or remove rules or record a no to a proposed change.

Answered by step 4:

- **Field names.** `approval` (`none`, `proposed`, `standing`, `explicit`), `approved_by` and
  `approval_sources` on every record type; `standing_rule` on a claim that rests on a rule.
- **Decision statuses.** `proposed` is Proposed. `stated` and `confirmed` say how a decision was
  made; it is Explicit when it cites the owner's saved words, and Agent's own when it was read from
  another source. A decision is never Standing. One saved before levels reads as Explicit if stated
  or confirmed, with `approval_evidence: not_recorded`.
- **Rules in `discover`.** Rules are records in the evolution state, beside the claims they govern.
  `discover` serves those in force: whole for the domains a request concerns, by name for the others.
- **Storage.** No format change and no migration. Rules and proposed changes are new record
  collections that an older release ignores; older records are read as their equivalent level.
- **Scheduled runs.** An unattended run may apply a rule in force, under the same checks. It cannot
  create or remove one.

## Order of work

1. `update_claim`: change named fields of an unprotected claim with a cited source, at
   `--write`, keeping its sources and authors. Implemented.
2. Level and evidence on claim changes: `correct_claim` cites its source, the level is
   recorded, protection follows from it, and the unattended profile exists. Implemented: claim
   versions carry `approval` (`none`, `proposed`, `standing`, `explicit`), `approved_by` and
   `approval_sources`; `correct_claim` and `update_claim` record `explicit` at `--write`, also over
   `serve-http`; `--write --unattended` and workers cannot; older protected claims read as
   `explicit` without a migration. `proposed` and `standing` are defined but refused on claims until
   step 4. See [EVOLUTION.md](../EVOLUTION.md#approval-who-wrote-a-change-and-on-whose-say-so).
3. Later-dated claims close earlier ones for `temporal` predicates. Implemented: for a `temporal`
   predicate with cardinality one, an open-ended dated claim ends when the next later-dated claim on the
   same subject starts. The close is worked out when read, never stored, so withdrawing or rolling back the
   later claim reopens the earlier one. Same-date values, an explicit end that overlaps, and undated claims
   beside dated ones still conflict. A later claim at any level may close an approved one; `capture_claim`
   refuses a lower-level claim that contradicts the approved dates, and automated work is shown as a
   conflict beside it. `query_domain` shows the current claim, answers `at`, and lists closed claims with
   `include_history`. See [EVOLUTION.md](../EVOLUTION.md#dated-claims-a-later-claim-closes-an-earlier-one).
4. The same levels on decisions, domain operations and identity merges, and standing rules
   in `discover`. Implemented: `create_standing_rule` and `remove_standing_rule` need the owner's saved
   words; a rule names one domain's predicates (and optionally fields, subjects and new values), a trigger
   and the evidence each use cites, and can cover claim changes only. `update_claim` and `capture_claim`
   take `approval='standing'` under a rule in force and `approval='proposed'`, which saves the change apart
   from the claims until `answer_claim_proposal` records the answer. Removing a rule leaves its claims as
   they are, marked `standing` with the rule's status. Decisions record `approval`; executing an operation
   and answering an identity question need the owner's saved words; the unattended profile can do none of
   the three. See [EVOLUTION.md](../EVOLUTION.md#standing-rules-a-routine-approved-once).
5. In each workspace: split mixed claims and relabel earlier corrections. The tools are implemented; each workspace's
   own claims are changed there, with its owner's word. `get_claim_history` reads a claim's earlier versions.
   `relabel_claims` gives a correction saved before levels its sources, authors and approval by field back, from
   the claim's own versions; the fields it changed stay `explicit`. `retire_claims` takes a duplicate or a split
   claim out of force, and can save its parts in the same step. `undo_claim_change` reverses either. Changing an
   approved claim this way needs the owner's explicit word, and one saved yes may cover a stated set; the
   unattended, worker and hosted profiles are refused. See
   [EVOLUTION.md](../EVOLUTION.md#a-claims-earlier-versions-relabelling-and-retiring).
