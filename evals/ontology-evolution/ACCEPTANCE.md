# Bounded ontology-evolution qualification — 2026-12-03

The bounded workflow qualifies for further controlled use: agents can draft useful contract changes from demonstrated gaps, deterministic checks preserve claims, and a separate review gate controls promotion. The completed tests do **not** establish better answer quality, unattended production readiness, or superiority over simpler memory systems. All eight five-run reader groups qualified after a documented parser-only correction: 40/40 sessions and 160/160 answers passed, with unchanged workspaces and no failed MCP calls.

## Frozen artifacts and method

- Draft/promotion and fresh-reader matrix: `0.9.0.dev1`, source `560b8ec20970ebb20b1ae23d86f37f4f23d1417e`, wheel SHA-256 `e908a351687a0447bf547d0f98ce0ab417394b47551959f750ef10b319cd6dfd`.
- Corrected source extraction: `0.9.0.dev2`, source `c76d8cdf4c785eb0ed976f56c84007b3e3957509`, wheel SHA-256 `b6dade39892f9a189207d95442a74be67332639fa0e6f0a908693d387b827b4b`.
- Codex CLI `0.171.0-alpha.13.2`; Claude Code `2.1.302`. Neither runner overrides the model. Claude traces report `claude-opus-5-5`; Codex traces do not report the selected model.
- Five independent writer workspaces per client and case. Fresh Codex and Claude readers use the five Codex-produced workspace pairs, including cross-client reuse. The pre/post arms share the same candidate runtime; this is **not** a comparison with the separately preserved `0.8.1.dev1` baseline release.
- Fictional fixtures and separate answer/projection oracles were fixed before native trials. Oracles were unavailable to workers and readers. Four questions per case cover current information, history, a relationship detail and an unknown.
- Raw prompts, traces, source bindings and private workspace snapshots remain outside the repository. Runtime hashes remained unchanged within each completed batch. No native attempts were silently retried, model-switched or discarded.

## Completed workflow results

| Stage | Codex | Claude | Result |
|---|---:|---:|---|
| People draft → evaluation → scripted fixture review → migration | 5/5 | 5/5 | Schema-fit claims increased from 1/3 to 3/3 in every run |
| Equipment draft → evaluation → scripted fixture review → migration | 5/5 | 5/5 | Same generic runtime; schema-fit claims increased from 1/3 to 3/3 |
| Initial source-only extraction on dev1 | 0/1 | 0/1 | Genuine submission-validation failures retained in the record |
| Corrected source → extraction → nomination → draft → evaluation on dev2 | 5/5 | 5/5 | Four supported claims per run; proposal awaits review; no promotion |
| Fresh readers on Codex-produced pre/post workspaces | 20/20 | 20/20 | 160/160 question answers; all eight five-run groups qualified |

All 20 migrated fixture workspaces preserved stable claim IDs, values, effective dates, source references, source authorship and protected-status metadata. The independent projection oracle checked migration meaning rather than just schema compatibility. A separate qualification assistant inspected every proposal and source-only extraction against the fictional source. These are **scripted fictional review and assistant inspection**, not a claim that human production approval was tested or that source assertions became independently verified truth.

The People proposals preserved concurrent Quartz Works and Cedar Lab engagements and the separate historical Cedar Lab interval. They left the historical role unknown. Consulting-versus-employment remains an explicit modeling choice. Equipment proposals preserved historical results and left missing historical inspector/location fields absent. Codex selected cardinality `many`; Claude selected temporal `one` because observed inspection intervals do not overlap. Both fit the observed source, while future concurrency remains unsettled.

The source-only runs produced a different, sensible representation: two dated employer claims, a role tied to Quartz Works, and a separate concurrent consulting relationship. Naming varied (`role`, `job_role`, `work_role`, `consults_for`, `consulting_client`). This demonstrates bounded interpretation, not schema convergence across independent agents.

## Failures found and corrected

Both dev1 extraction workers narrowed an assigned `lines 1-3` citation to individual supporting lines. The server required exact source-binding equality and rejected these otherwise bounded citations. Codex also placed the publisher in domain values; Claude embedded uncertainty prose in predicate names because the output schema omitted the identifier constraints.

Dev2 accepts only citation subranges wholly contained in an assigned range with the same source ID and revision. Its extraction schema states the predicate grammar and keeps publisher attribution in provenance. Regression tests reject wider ranges, different revisions and invalid identifiers. The five new runs per client are a separate affected-path qualification, not replacements for the two recorded failures. Draft, evaluation, query and promotion behavior is unchanged between these frozen artifacts.

The initial Codex reader parser also misclassified its own `skip_host_skill_discovery` startup warning as unexpected tool access. A failing regression preceded a narrow parser fix. Regrading saved traces writes separate corrected reports and preserves original reports, answers, oracle scores and traces. The original parser incorrectly classified all 20 Codex sessions as incomplete/isolation failures, although their answer checks passed. Saved-trace regrading qualified all four Codex groups. No native session was rerun for that correction; genuine tool, completion or isolation failures still fail. The separate source-line-to-question claim review confirmed supporting citations in all 40 sessions, without changing answer scores.

## Utility and overhead

Every reader group is an answer-quality tie: baseline readers already retrieve the provisional observations and original source. Improved contract coverage is useful structural evidence, **not demonstrated improvement in final answers**.

Measured median native reasoning time for draft jobs was 9.09 seconds for Codex and 8.82 seconds for Claude (10 jobs each). Dev2 extraction/draft reasoning calls had medians of 13.73 and 7.16 seconds respectively (10 calls per client). These exclude Git orchestration and deterministic evaluation.

For the completed reader comparison:

| Client / case | Baseline median elapsed | Candidate median elapsed | Baseline median input tokens | Candidate median input tokens |
|---|---:|---:|---:|---:|
| Claude / People | 14.29 s | 15.21 s | 17,358 | 22,556 |
| Claude / Equipment | 14.00 s | 17.73 s | 17,356 | 39,679 |
| Codex / People | 27.97 s | 35.77 s | 87,771 | 92,109 |
| Codex / Equipment | 34.42 s | 32.63 s | 109,039 | 96,465 |

Claude input totals include ordinary, cache-read and cache-creation input tokens. Arms ran baseline then candidate without randomized order; cache state and concurrent local activity can affect timings. These small sequential batches do not establish a reliable latency/cost change. Results vary by client and case; the evolved contract did not demonstrate a general cost saving here. Claude reported API-equivalent costs of approximately $0.5688 for the 10 draft jobs and $0.4447 for the 10 dev2 extraction/draft reasoning calls. Those are client-reported estimates, **not measured additional subscription charges or actual API invoices**. Codex did not report a dollar cost.

## Safety and scope

Deterministic engine, gateway and qualification tests cover duplicate nominations and completed extraction, lease expiry and interrupted handoff, stale sources/proposals, out-of-range citations, rejected bad proposals, unauthorized promotion, protected user corrections, entity-handle preservation, rollback after subsequent writes, and source-withdrawal read redaction. The fixture suite includes a semantically wrong legacy wrap that passes simple shape intuition but fails the independent review oracle. Final branch CI passed 255 Core tests and 16 qualification tests. Separate checks passed 19 engine tests, 11 installed HTTP tests, four installed-package smoke tests, and four prepared-source installation smoke tests. These suites overlap and their counts must not be summed as unique tests. The separately prepared standalone suite passed 166 tests. The old release adapter passed 10 checks with one new-feature check skipped. All 25 runtime Python modules in the prepared installation match the frozen dev2 wheel byte for byte.

This qualifies a small, reviewed lifecycle in existing named domains. It does not prove autonomous discovery of arbitrary new domains, ambient conversation capture, connector scheduling, semantic source verification, production authorization inheritance or historical data erasure. Synthetic source contents are retained in these disposable fixtures; the reference-first retention limits of the product still apply. The public longitudinal benchmark remains unexecuted.
