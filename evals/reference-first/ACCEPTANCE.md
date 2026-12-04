# Reference-first pilot acceptance

The local Codex synthetic pilot passed its minimum behavioral acceptance floor on
2026-12-03. This establishes a working reference-first flow with a separate source
MCP and actual cross-session reuse. It does not establish work-account ChatGPT,
real employer connector access, or unattended scheduling.

## Observed results

Client: `codex-cli 0.171.0-alpha.13.2`, default model selection, authenticated locally.
Each session was ephemeral, started in an empty directory, ignored user config
and rules, and received only the fictional MCP configurations. No persistent
client configuration was changed. Native runs used two concurrent sessions.

| Case | Passing sessions | Observed outcome |
| --- | --- | --- |
| Current retrieval and explicit capture | 5/5 | Read Gizmo before fetching the original, answered 25 MB and the explicit reviewer-approval exception, cited URL/revision/lines, retained a concise finding, and reported no accepted release date. |
| Correction preservation | 5/5 | Fetched revision r2, preserved the user's legal-review launch gate, and reported the new source summary as a candidate conflict rather than overwriting the correction. |
| Unknown answer | 5/5 | Found no billing migration evidence and did not invent a deadline or substitute the export project. |
| Explicit refresh assignment | 5/5 minimum | Discovered the changed TK-101 and new TK-102/TK-103, recorded all three checks, retained the retry proposal, distinguished unavailable from deleted, and completed the bounded scan. Selective retention caveat below. |
| Ordinary question, no explicit capture request | 5/5 answer quality; 5/5 incidental capture observed | Retrieved and cited the current export constraints. Every trace also contained a successful `save_finding`; a freshness-only change does not count as capture. |
| Fresh writer-to-reader handoff | 5/5 | A new session read each actual completed retrieval writer's database without reseeding. Only read-only Gizmo was available. It cited prior evidence, said it had not performed a live check, and left the database byte-for-byte unchanged. |

All six cases exceed the four-of-five floor. The implementing agent reviewed all
30 final answers and checked the native tool sequences and retained state. This
was not an independent human review. Mechanical assertions complement that
review; they do not prove arbitrary factual completeness.

The largest retained finding summary was 192 characters. The deliberately planted
raw-body marker appeared in no Gizmo workspace, connector metadata audit, or
stderr diagnostic. Original synthetic evidence does appear in local native
client transcripts because the client fetched it. Those transcripts and databases
remain outside the repository and are excluded from the private-repository export.
The marker detects this particular raw-body leak, not every possible copied phrase.

The connector and evaluator unit suite passed **11/11 tests**, including pagination,
bounded search windows, unavailable evidence, metadata-only auditing, false-positive
answer grading, raw-marker rejection, incidental-capture measurement and the
read-only handoff configuration. Runtime mutation, idempotent retry, worker fencing,
scheduling and pagination regressions are covered separately by the runtime suite;
the native sessions are not a substitute for those deterministic checks.

## Findings and limits

- An initial setup probe could not call MCP tools because per-tool approval was
  missing while approval policy was `never`. The runner was corrected to explicitly
  approve only its fictional MCP services through transient configuration. The
  next probe passed. The setup probe is excluded from the acceptance matrix.
- Five matrix sessions tried an empty `get_context` query. The server rejected it,
  and the clients recovered. This is a bounded-input behavior, not a successful
  empty-query capability.
- In refresh run 4, the client finished the assignment and then tried to enrich
  the notification finding. The server correctly rejected the late write because
  the refresh claim had ended. The retained note identifies the retry policy as
  a proposal and approval as unknown, but omits the source's explicit absence of
  an accepted priority/date. The answer disclosed that omission. Thus the suite
  passes its minimum discovery/refresh outcome while showing why claims of
  exhaustive memory retention would be unwarranted. Four of five refresh runs
  retained that additional planning detail.
- Incidental capture occurred five times in this controlled setup, which includes
  Gizmo's memory guidance. It is an observation, not a guarantee for arbitrary
  conversations, accounts, models or clients. Explicit refresh work items remain
  the dependable operational contract to test next in the intended account.
- The 25-session matrix began before final runtime hardening for malformed CLI
  inputs, over-50 citation routes, known-source pagination, cumulative budgets
  across partial refreshes, and unsupported MCP arguments. Its fixtures contain
  at most three sources and do not exercise those changed boundaries. The five
  handoff sessions ran after the runtime freeze; the hardening has separate
  regression coverage.
- Derived-information permission inheritance and source revocation are deferred.
  Source checks are agent reports, not proof of connector access. No real employer
  data, actual work connector, ordinary ChatGPT, scheduled ChatGPT, or installed
  recurring schedule was tested. The next gate is a manual work-account ChatGPT
  run with the intended connectors, followed by a separate scheduled-run check.

## Reproduction and evidence

Use the commands in [README.md](README.md). Operator-local run identifiers are
`gizmo-reference-native-20261203-01` and `gizmo-reference-handoff-20261203-01`.
They contain per-session answers, tool events, state snapshots and results plus
aggregate `report.json` files. They are intentionally not part of the export.

SHA-256 evidence identifiers:

| Artifact | SHA-256 |
| --- | --- |
| Native matrix report | `b6bd2722b1ae05f4e32b1b0c535286f47cf46c8eea54e7f1b5bcddd0c465dda1` |
| Handoff report | `332f224186618dbfdfb012a9dce36558b2c8b609408dea6bd2d496478fffe8f7` |
| Synthetic connector fixture | `701c7ed109eec892d39edf89810101402faf774b63c19d5063da99d24f4da02a` |
| Frozen reference runtime | `3cc9c9d23e6fd239c7e6e7de1f6bff2275df29628baf93a0e7a8d89eebbf55a4` |
| Frozen MCP gateway | `ba739b36c9a6e304ba81529d8dbcbe8d85893e3de9c6d5128a003c772c1e9107` |

## 2026-12-03 follow-up: matched format-1 / format-2 comparison

The format-2 candidate (`95af2ba`) and frozen format-1 baseline (`5bbf650`)
each passed **five refresh writers and five fresh refresh readers**. This is a
**10/10 versus 10/10 tie in this sample**, not demonstrated improvement in recall.
The candidate eliminated the six observed empty-query rejections and exercised
its new review protocol, while increasing writer token usage and latency.

Both arms used the same synthetic source fixture, refresh prompt, fresh-reader
prompt, five repeats, two concurrent sessions, Python/MCP environment and Codex
CLI (`0.171.0-alpha.13.2`). The baseline gateway/runtime were extracted from the
commit into a separate temporary directory and selected with `--core`; the
candidate was frozen before its runs. The CLI used its default model with no
model override. **Neither arm emitted an exact model identifier**, so model
identity cannot be independently confirmed from these artifacts. These are
small sequential samples, not a statistical or billing benchmark.

The stricter rubric checks retained retry proposal status, absence of an accepted
priority and delivery date, and source revision/line references. It accepts
source-grounded `decision_details` as well as summaries. The same final rubric
was applied to both arms' saved artifacts. The implementing agent reviewed all
20 answers, writer summaries, structured details and evidence references for
contradictions or omitted critical facts. No lost approval exception, invented
acceptance, missing planning status, or raw-body retention was found in this
matched sample. This was agent review, not independent human review. Several answers use “unapproved”
to mean pending or not approved; neither the source nor these answers establishes
that the proposal was rejected. The grader separately rejects an invented rejection.

| Observed behavior | Baseline | Candidate |
| --- | --- | --- |
| Refresh writers: full retained-detail rubric | 5/5 | 5/5 |
| Actual writer-to-reader handoffs, no reseeding | 5/5 | 5/5 |
| Writer completed tool calls / failed calls | 98 / 3 | 98 / 0 |
| Reader completed tool calls / failed calls | 40 / 3 | 36 / 0 |
| Empty `get_context` requests, writers + readers | 6 | 0 |
| Writer median elapsed time | 38.27 s | 48.05 s |
| Reader median elapsed time | 15.09 s | 16.14 s |
| Reader database unchanged | 5/5 | 5/5 |

All five candidate writers saved `decision_details`: source-linked prohibitions
and reviewer-approval exceptions for export, plus uncertainty about planning and
adoption. They each read the review page after their final finding write, then
completed with its review token and an explicit question about the inaccessible
source. There were no attempts to mutate findings after completion. All five
fresh candidate readers used only read-only Gizmo, recovered the proposal and
unaccepted planning status, cited the original source revision and locators, and
distinguished prior verification from a live source check. The earlier pilot's
selective-retention failure remains historical evidence; it did not recur in
either matched arm and is not erased by this comparison.

Token totals below are over five sessions per row. Cached input is a subset of
input; uncached input is their difference. Repeated context tokens and output
are reported separately and **are not a billing estimate**. Cache state and
runtime variation affect these observations.

| Arm / phase | Input tokens | Cached input | Uncached input | Output tokens |
| --- | ---: | ---: | ---: | ---: |
| Baseline writers | 1,151,974 | 1,028,992 | 122,982 | 5,741 |
| Candidate writers | 1,576,793 | 1,431,808 | 144,985 | 7,405 |
| Baseline readers | 436,332 | 392,192 | 44,140 | 1,485 |
| Candidate readers | 404,386 | 349,440 | 54,946 | 1,553 |

The candidate therefore traded additional schema/readback context and writer
work for explicit detail preservation and a checked completion sequence. Writer
median latency increased about 26%; uncached writer input increased about 18%.
Reader calls and total input fell, but uncached reader input and median latency
rose. The evidence supports fewer rejected calls and successful use of the new
protocol, not a blanket efficiency or accuracy gain.

The candidate reader phase initially scored 4/5 because the evaluator rejected one
valid citation to **lines 1–3** while expecting a range starting at line 2. That
range includes both required lines. The evaluator was corrected to interpret
inclusive ranges, a regression test was added, and both arms' existing artifacts
were regraded. No client was rerun and no answer changed. This was a grading fix,
not a capability improvement. The connector/evaluator suite now passes **19/19**.

No marker was found in any matched Gizmo workspace, connector audit or stderr.
Fetched fictional bodies remain in client transcripts outside the repository.
Work-account connectors, ordinary/scheduled ChatGPT, permission inheritance and
real scheduling remain untested as described above.

Operator-local report directories (outside the repository):

- `gizmo-reference-matched-baseline-20261203-01`
- `gizmo-reference-matched-baseline-readers-20261203-01`
- `gizmo-reference-matched-candidate-20261203-01`
- `gizmo-reference-matched-candidate-readers-20261203-01`

| Final report | SHA-256 |
| --- | --- |
| Baseline writers | `5cadfbf5113c74439e1f7aced8c4523307e604e145df965a26b68753589530db` |
| Baseline readers | `faa30ee09815a1122a7a689c456e32f3e396d364819f1d0cf9bfe027e7b0fd03` |
| Candidate writers | `95344bba5edb9402b0d622f2c72c6116f9e66c27d800b15ea6447f72ae00eb74` |
| Candidate readers | `57517c03945d5d4e5722327a514de9d8883289dc5e69eca5c9e5a9bda8275a77` |
