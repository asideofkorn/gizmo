# Generic knowledge-evolution experiments

This runner compares direct source retrieval, incremental Markdown memory, shared
provisional claims and reviewed domain evolution over any frozen private corpus.
It supersedes the corpus-specific runner for new experiments. Historical Pylon
artifacts and their original runner remain unchanged and verifiable.

The default condition exercises source-bound claims and reviewed domain contracts.
An optional frozen `graph_mode` condition now registers generic entity handles,
links relationships through source-bound claims, and exposes resolution tools to
fresh readers. See [graph setup and qualification](GRAPH-TESTING.md). The original
overnight experiment did not use this condition and remains evidence only for
claim/domain behavior. Deterministic graph fixtures do not establish autonomous
model quality. All four native reader arms retain source access, so successful
answers do not establish ingestion recall or memory-only performance.

The source packet is `sample.json` with schema_version 1, a dataset_id slug,
source_kind, snapshot_note, and entries. Each entry has source_id, title, exact
text and optional source_author, url (HTTPS), observed_at, effective_at, coverage,
provenance and revision. Revision is SHA-256 of exact UTF-8 text; omitted revisions
are computed. Locators address text.splitlines() without injected headers. Source
metadata does not establish identity, truth, clinical validity or completed work.

The private operator directory contains:

- chronology.json: batches with sequential batch_id (`batch-1`, ...), source_ids
  introduced exactly once and evaluate boolean (default true). A recipe can be
  one batch; other corpora may use multi-record batches. Readers need run only at
  selected evaluate=true checkpoints. Optional reader_memory_policy is
  `available` (default) or `guided`. Optional `graph_mode` is a boolean, default false.
- questions.json: checkpoints exactly for evaluated batches, each with questions
  containing question_id, question and partition (`development` or `heldout`).
- grading_key.json: the same question IDs/partitions, atomic required_facts with
  source_ids and optional exact evidence bindings. Keys never enter workers or
  readers. Semantic grading is a separate blinded operation.
- Optional selection_manifest.json, coverage_audit.json, evaluation_protocol.json
  are preserved with hashes.

Capture processes original source lines in order in windows targeting at most
5,000 text characters and 200 lines per native session by default. Operators may
set `capture_window_target_characters` in chronology.json to an integer from 1
to 20,000; the selected target, exact windows and resulting session counts are
frozen before execution. Larger windows are a separately registered condition,
not an automatic retry of a failed attempt. Original source IDs,
revisions and line numbers remain unchanged; every line is exposed exactly once.
A single line above the target stays intact and is marked explicitly (the source
adapter still rejects lines above 20,000 characters). A batch requiring more than
32 windows fails preparation: split the exposure batch before launching it.
The batch-wide limit remains 32 claims: each unit receives
`ceil(remaining claims / remaining units)` capacity, and unused capacity carries
forward. A short single-record batch still receives one 32-claim session.
Per-unit schema limits enforce this allocation.

The available reader condition exposes each arm's tools without requiring a
memory lookup. The guided condition adds the same conditional memory-first
instruction to all arms, then allows original-source fallback. Guided readers
first list domains using `discover_evolution(include_details=False)`; the public
Core interface recommends the same compact navigation while preserving its
legacy detailed default. The independent `query_evidence_format` operator setting
is `full` by default or `compact_v1` for the production API’s exact metadata
reference representation. The adapter fixes that choice for claims/evolved
readers; an agent cannot switch the experiment’s representation. Contract, claim
and citation access stay unchanged, and compact responses may be larger for
sparse results. Record actual token and task outcomes rather than inferring
savings from format choice. Register this
choice before execution and report it separately: tool availability does not
establish that a reader used memory. Each reader report records memory invocation
and its order relative to source retrieval, independently of answer accuracy or
structural success. Invocation alone does not prove useful semantic reliance.

Known context refreshes after each unit. It retains supported canonical values,
source bindings, authorship, corrections and temporal provenance while removing
expanded evidence and redundant query metadata. These prior claims are context,
not independent evidence for new claims. New claims may cite only the current
unit’s original line intervals, including when a prior known claim references
another part of the same source. Citations outside those intervals fail before
either store is changed. Missing context from a neighboring window must remain
an explicit limitation. This narrows joint extraction across records or windows; later domain drafting still receives all captured claims and their
evidence. Unit-specific operation identifiers
prevent collisions; individual session artifacts and cumulative capture reports
remain available even if a later unit fails. Wiki maintenance stays one session
per batch, and domain workers start after all capture units finish. Preparation
reports actual capture-unit counts and the minimum capture/wiki/reader sessions;
drafting, independent review and grading are additional work. The 32,000-character serialized-result limit now applies per unit; aggregate
result size may exceed the former single-response batch limit, while the batch
claim count remains at most 32 and each retained value remains at most 2,000 JSON
characters. Reports record unit and aggregate result sizes. Splitting calls
changes call, byte and time budgets; it does not preserve an identical writer
budget, so compare registered rounds explicitly.

Capture and wiki instructions require context-bearing headings or list
introductions in cited spans when necessary to support a value or relationship.

Optional chronology budget fields: native_calls (default 80), active_seconds
(4500), per_call_seconds (180), worker_seconds (600), worker_jobs_per_batch (16).
Budget limits include failed attempts. Operator review pauses are separate.

Use the installed runtime's Python environment (with MCP/jsonschema):

```sh
python prepare.py prepare --sample /private/dataset/sample.json --operator /private/dataset/operator --out /private/prepared-round-1 --runtime /private/installed/gizmo_core/runtime
python experiment.py start --prepared /private/prepared-round-1 --out /private/run-round-1 --client codex
python experiment.py advance --run /private/run-round-1 --execute
```

Each advance pauses at awaiting_review. Inspect only prefix sources and proposals;
never pass the evaluator key to the proposal reviewer. Write a receipt matching
review.json's SHA-256 and its candidate set with explicit approve/reason and
source_support_reviewed/meaning_preserved/retention_reviewed assertions. Then:

```sh
python experiment.py review --run /private/run-round-1 --receipt /private/receipt.json
python readers.py --run /private/run-round-1 --execute
```

Run readers only for phase ready_for_readers. A nonevaluated checkpoint returns
ready after review. Repeat until complete. No implicit retry, provider fallback,
publication, live-source update or automatic promotion occurs. Run independent
datasets in separate processes/workspaces to avoid runtime import and state
collisions. A global orchestrator must bound overall concurrency/deadline.
Capture and reader timeouts may exceed 240 seconds; each Core reasoning job is
still capped at 240 seconds to respect its worker lease contract. A failed native
attempt records bounded content-free event counts, stdout/stderr byte counts,
fixed error categories and elapsed/stalled-output time before temporary traces
are discarded. Arbitrary event names, IDs, messages, model output and source
content are never retained in these diagnostics. A timeout remains a failure;
partial output is not accepted as a result. Schema-invalid returned JSON is
retained within the native result-size limit as private `rejected-result.json`,
with separate schema-validation metadata. It never becomes `result.json` or
changes Core knowledge; the failed attempt still consumes its execution budget.
Effective interval fields accept only calendar-valid `YYYY-MM-DD` dates (or
null/omission); exact source timestamps remain in values when useful. Schema
checks do not silently truncate timestamps or invent effective dates.
Generated domain, predicate and object-field identifiers must be lowercase ASCII;
outputs are never automatically renamed or retried. These counters help investigate
stalls but do not establish their cause. Native input is written once to a
bounded temporary UTF-8 file, so delayed client reads remain complete while the
coordinator polls process completion and output limits. All input/output spools
close after success, failure or timeout.

`complete` means the scheduled stages finished, not that every answer passed.
Recoverable tool errors or invalid answers remain failed reader verdicts while
the other independent arms run. `failed_reader_checkpoints` records these stages;
checkpoint reports distinguish `all_sessions_attempted` from
`all_structural_checks_passed`. Execution or integrity failures still stop the
affected dataset. Failed arms are never silently retried or counted as passes.

Prepared manifests hash source prefixes, operator materials, native runtime,
harness and transitive reader helper. After code changes, prepare a new round and
start clean workspaces; never resume a blocked attempt as though it succeeded.
The source adapter paginates complete selected text for capture and wiki workers;
readers receive only configured MCP tools and must retrieve bounded pages.
Fetch end lines are upper bounds, capped by the actual source length and page
limits. Returned bindings describe exactly what was retrieved; citation
validation never accepts an out-of-range requested span.

Bodies, questions, answers, traces and clinical/financial/career source detail
stay in mode-0700 operator-private directories; only generic code, fictional
regressions and aggregate reports belong in the repository.
