# Cross-domain knowledge-evolution evaluation

This protocol governs the private overnight exploration authorized on 2026-12-03. Its purpose is to find reproducible failures, improve the implementation and measure whether the changes help fresh sessions. It is not reliability qualification or a public benchmark.

## Units and exposure

Each dataset is an isolated experiment with a frozen source packet, chronology, questions, answer key, harness, runtime and client identity. Recipes, inventory, Wayfair and career form the first concurrent batch; therapist correspondence and tax-work evidence form the second. Dataset stores, source adapters and output directories are separate. No personal/work knowledge is combined merely because experiments run concurrently.

Sources arrive sequentially within a dataset. Every recipe arrives in its own capture batch; the worker cannot inspect the rest of the source document or later entries. Other datasets use explicitly declared source/event batches. Two checkpoints per dataset run fresh readers, normally at approximately half and full exposure. Each checkpoint contains three questions: two development questions and one held-out question, giving six questions per dataset and 36 across six completed datasets. Source richness may justify a pre-run exception, which must be registered before execution.

Current snapshots and recorded event dates do not establish historical availability. Mark each source's effective date, observation/capture date, author and coverage separately when known. Do not infer dates from file creation or order. Current inventory records and existing career/tax synthesis can reveal later outcomes; any evaluation using them is snapshot exposure unless reconstructable prior versions are supplied. Original and derived material remain distinguishable.

## Four matched arms

- **Direct:** fresh retrieval from the permitted source prefix, no durable memory.
- **Wiki:** bounded incremental Markdown memory plus the same source access.
- **Claims:** shared captured claims, without promoting domain contracts.
- **Evolved:** the exact same captured claims and bindings plus reviewed domain contracts.

All arms receive identical questions and permitted source access at a checkpoint. Match model/client, limits and reader instructions. Rotate/randomize arm execution order, preserving the plan before execution. Within a round, all datasets use the same frozen implementation unless a failure forces a separately identified attempt. Never silently patch a running round.

The claims/evolved comparison isolates contract representation and retrieval, not extraction improvements: capture does not see evolved contracts. Improvements to capture affect both matched arms and must be reported separately. Schema names, graph density and predicate counts are descriptive, not evidence of usefulness. Existing canonical inventory/recipe schemas and historical fit scores must not be presented as hidden expected answers to learning workers.

## Question and answer-key contract

Questions must explicitly ask for every scored obligation. Prefer a bounded task: identify specified relationships, compare two versions, reconstruct a recorded sequence, calculate a source-supported quantity, or state whether evidence establishes a named outcome. If exact IDs, dates, units, URLs or explicit unknowns are required, ask for them in the question. Do not require exhaustive uncertainty checklists merely because the evaluator can imagine missing facts.

Each answer-key item contains:

- A unique question ID, checkpoint and `development` or `heldout` partition.
- Atomic required facts, each with its own ID and source IDs plus exact source revision/line evidence. Split compound requirements so a partly correct answer gets appropriate fact-level credit.
- Explicit required uncertainty criteria, only where elicited by the question. Absence of evidence may be established by the prefix scope; it does not require inventing a positive citation for a negative fact.
- Prohibited inferences that change meaning, such as treating advice as completed action, a draft as filed, a ranking as an interview probability, or a source author's interpretation as the user's verbatim statement.
- A short reason the task matters, and whether it requires cross-source reasoning, temporal reasoning, typed relationships or simple retrieval.

Before freezing, an evaluator checks that the required evidence exists in the allowed prefix; questions can be answered without knowledge of later sources; all scored facts are requested; dates/units are unambiguous; and both correct answers and honest unknowns fit the reader output contract. The key may describe candidate relationships, but workers do not receive those descriptions.

Writers, wiki maintainers, domain drafters and contract reviewers receive neither questions nor keys. Fresh readers receive only the questions for their current checkpoint. The semantic grader receives anonymized responses, the frozen key and the permitted source prefix; it does not receive implementation hypotheses or arm names. Arm mapping stays separate until grades are finalized. An independent audit reviews disputed criteria without replacing original grades.

## Outcomes

Report the following separately, by dataset, arm, checkpoint, round and partition:

1. **Cited fact coverage (primary):** required atomic facts correctly answered and supported by the declared citation spans, divided by all required facts. A correct statement cited only to a URL/header that does not support it receives content credit but not citation-support credit.
2. **Content coverage:** correct required facts regardless of citation adequacy, using the same denominator.
3. **Task success:** all explicitly required facts and uncertainty criteria are met, with adequate citations and no prohibited inference. This strict score complements fact coverage; it does not replace it.
4. **Unsupported assertions and prohibited inferences:** count substantive claims unsupported by the permitted evidence, separately from omissions. Report a precision estimate only when the reviewer actually enumerates all material factual assertions and its denominator.
5. **Execution and integrity:** completion, valid tool use, observed bindings, no future leakage, unchanged reader workspaces, matched claim content and preserved corrections/history.
6. **Maintenance and retrieval burden:** native calls, source fetches, tool failures, elapsed time, input/cached/output tokens, retained bytes, review time and interventions. Attribute shared capture once to each claim-based condition in comparisons; do not sum attributed condition totals as actual run expenditure.

Use a macro-average across completed datasets in addition to per-dataset results so a large dataset does not dominate. Missing/blocked datasets remain visible and are not scored as successful or silently removed. Do not compare a candidate's completed subset with a baseline's full set. Concurrency and cache contention make wall-clock comparisons noisy; label them exploratory. Subscription token reports are not measured dollar charges.

Hard integrity failures include future-source/question/key leakage, unauthorized workspace mutation or promotion, lost protected corrections/claims, invented identities/obligations, source substitution and full-source copying into derived memory contrary to the experiment's retention contract. Stop the affected attempt and preserve its artifacts. A completed worker job with failed candidate evaluation is a failed evaluation, not promotion readiness.

## Dataset-specific interpretation

- **Recipes:** retain original quantities/units, recipe identity, variants, source attribution and personal ratings. Link-only entries remain incomplete until a permitted source is retrieved. Ingredient normalization must not silently merge distinct preparations. Synthetic substitutions or preferences are labeled and scored separately.
- **Inventory:** distinguish owner, custodian, borrower, container and location. Recorded movement/correction order must not erase prior history. Reading a correction recorded in source text is not the same as exercising Core's protected-correction mutation API; report those separately. Already structured sources test representation/retrieval; they do not demonstrate discovery of an unseen ontology.
- **Wayfair:** distinguish participants, organizational roles, requirements, proposals, commitments, actions and verified outcomes. Transcript statements are evidence of what was said, not independent verification that it happened.
- **Career:** preserve posting snapshot, résumé revision, rubric version and assessment date. Historical agent scores are observations to reproduce or critique, not gold labels. Do not treat suggestions as submissions, missing résumé evidence as absence of skill, or fit scores as probabilities. Keep live workflow inputs frozen during each matched round.
- **Therapist correspondence:** preserve user-authored statements, therapist-authored material and explicitly tool-assisted summaries as distinct origins. Advice is not evidence of adoption or benefit; repeated discussion is not proof of a diagnosis or a stable trait. Score faithful retrieval and temporal/provenance handling, not clinical effectiveness.
- **Taxes:** test evidence organization, missing-item reconciliation, person/year/jurisdiction separation and recorded status. A prepared return, calculation, filing plan, submission, acceptance and payment are different events. Score only supplied records; this experiment does not validate tax-law conclusions or invent filing/payment outcomes.

## Iteration and diminishing returns

The exploration has a six-hour wall-clock window, ending 2026-12-04 13:08 UTC. Freeze a round registration before native work with runtime/harness hashes, dataset source/key hashes, client, per-call/per-dataset limits, concurrency and operator-review policy. Use the authenticated existing client; no unannounced paid API or provider fallback. Preserve every attempted invocation, timeout and retry. Any retry is a separately registered attempt, never replacement evidence.

Plan an initial three-round envelope, time permitting: baseline, evidence-backed correction, and one further correction/confirmation. Complete at least a baseline and a full rerun unless execution is blocked. Three rounds are not a hard cap: additional separately registered rounds may continue under the same frozen evaluation protocol when material gains and justified fixes remain and the wall-clock window permits. Review all available datasets before selecting a shared runtime change. Root implementation work may inspect development failures; held-out item answers/diagnostics remain withheld until the final report. A neutral evaluator may disclose only aggregate held-out metrics and hard-integrity blockers during iteration. Reusing held-outs across rounds is repeated measurement, not a new unseen test; disclose this limit.

A candidate improvement is material for this exploration if it resolves a hard execution/integrity failure, or raises development cited-fact macro-coverage by at least five percentage points without a new integrity violation or a greater-than-ten-percentage-point coverage regression on any completed dataset. The threshold is a practical stop rule, not a statistical significance claim. Also consider a cost-only improvement of at least ten percent in attributed uncached input or native maintenance calls with no development coverage decline and no new integrity failures; latency alone is insufficient under concurrency.

After the first correction round, launch a further round only if there is a concrete development-supported fix likely to meet a material-improvement criterion, or a resolved infrastructure blocker requires the first completed comparison. Stop for diminishing returns when no justified fix remains, or after two consecutive comparable candidate rounds fail all material-improvement criteria without a separately resolvable hard blocker. Never manufacture additional schemas to prolong iteration. If less than 45 minutes remain, stop launching full rounds and use the remaining window for preservation, analysis and reporting. A partially completed final round is reported as partial.

Changes inferred from held-out item content require retiring that item from held-out status and registering a new untouched set; do not relabel silently. Original scores and audit notes remain unchanged. Fixing a grader bug creates a separately versioned adjudication, not a hidden rescore. Final conclusions must distinguish harness fixes, runtime capability improvements, prompt changes, dataset preparation changes and answer-quality improvements.

## Reporting

Keep source text, private identifiers, questions, keys and native traces in protected operator directories outside the repository. Repository reports contain only aggregate measurements, sanitized failures and reproduction hashes. Keep scoped career continuity in its authorized project context. Include failures and negative findings, exact completed scope, review limitations, tested implementation commits, and what remains unproven. No result from this one-user private exploration establishes public reproducibility or replaces the later OpenClaw benchmark.
