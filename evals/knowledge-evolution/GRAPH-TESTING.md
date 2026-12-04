# Generic graph evaluation

The harness can now register source-bound entity handles and retain relationships
between them. This is optional evaluation infrastructure; it adds no People
vocabulary to Core and does not change the frozen overnight experiment.

Set `"graph_mode": true` in the private operator `chronology.json` before
preparation. The option is frozen in `manifest.json`. Omission preserves the
original claim-only condition. The capture response then includes `entities`
with local IDs, labels, optional kind/aliases/keys, and exact source bindings.
Use `$entity:local_id` in claim subjects/values for newly declared entities, or a
previously registered `ent-` handle when the evidence establishes identity.
The coordinator validates all references and exposed line intervals before
registration. It assigns identical handles in the claims/evolved arms, submits
relationships through leased claim-extraction work, and checks entity and claim
parity. Limits are 32 new entities per capture response and 256 per workspace;
existing claim and response-size budgets still apply. Known entities remain
available to subsequent capture windows, even before any contract is accepted.

The adapter's `--graph-mode` exposes `discover_graph`, `resolve_entity` and
`identity_questions` to readers; writers also receive `capture_entity`.
Use the revision from `discover_graph` for entity writes and the revision from
`discover_evolution` for claim writes. Core stores these in separate Git refs.
Relationships use `capture_claim`/`query_domain`: an entity subject with an entity
value, or a flat object containing target and role. Clients traverse by resolving
names and querying linked handles. This is not a specialized graph query language.
Identity merging, user correction, schema adoption and promotion remain outside
these writer/reader profiles. The tools use standard MCP and have no client
provider dependency.

Entity provenance retains exact external source ID, revision and locator in
Core-compatible reference strings. Source bodies stay in the frozen packet.
All registrations remain agent-reported; structural binding checks do not prove
that a source supports a label, identity key or relationship. A matching name
creates an identity question, never an automatic merge. Unknown temporal bounds
remain null: a date query can include such a claim, which is not proof that the
relationship held on that date.

Cross-store writes are not atomic. Interrupted mirrored registration leaves the
attempt blocked, with partial receipts preserved; a later parity check refuses
to treat it as a completed matched run. Individual entity retries recover the
original receipt using the same operation ID. Do not silently resume a blocked
experiment or overwrite a failed attempt.

## Deterministic qualification

Run with an interpreter containing the Core dependencies:

```sh
python -m unittest discover -s evals/knowledge-evolution -p 'test_*.py' -v
```

`test_graph.py` uses fictional people and organizations to cover:

- Empty workspace, People seed schema fixture, and unrelated storage seed schema
  fixture; the same facts and handles remain available in all conditions.
- Two distinct people named Casey Example, employer changes, concurrent advisory
  roles, unknown dates, and later person-to-person links using existing handles.
- Source-bound registration, leased relationship extraction, unseeded contract
  drafting/evaluation and explicitly reviewed promotion.
- Protected user corrections and original history surviving contract updates
  and rollback; workers cannot approve their own contract changes.
- Invalid/future/stale source bindings, unseen line intervals, unknown handles,
  duplicate local IDs, invalid keys/dates, receipt retries and interrupted writes.
- Actual stdio MCP registration and relationship capture followed by a separate
  fresh reader process; read-only and promotion boundaries remain enforced.

The seed schemas are fixtures defined outside Core. These tests use the existing
operator bootstrap API; they do not deliver a distributable seed-schema installer
or automatic update/migration system. Current contract grammar validates entity
handles and value shapes, not arbitrary endpoint-kind or cardinality constraints
beyond its supported grammar.

No model is invoked by this suite. Scripted extraction/reviewer outputs test the
infrastructure and preservation rules, not autonomous semantic reasoning quality.
A live Claude/Codex comparison still requires a frozen exact provider/model/role
manifest, bounded quota, independent questions and semantic grading. The legacy
native runner still lacks complete model/budget enforcement: do not use its
implicit model defaults for a new qualification. Do not rerun the six private
corpora merely to verify these changes.
