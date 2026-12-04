# Exploratory archive pilot — 2026-12-03

This pilot used fifteen real historical support entries from six monthly archives,
with five different questions. Five independent writer sessions were followed by
five fresh readers using the actual writer databases. Readers had read-only Gizmo
and no source connector. All source material, questions, answer keys, transcripts,
answers and databases remain in operator-private storage outside the repository.
This report contains no source identities, ticket text or operator questions.
The later [structured-metadata follow-up](#structured-metadata-follow-up--2026-12-03)
below preserves and extends this original result.

This is **one writer and one reader per question**, below the five-repeats-per-case
acceptance floor used by the synthetic suite. It is exploratory evidence, not a
reliability estimate or proof of readiness for a live work-account deployment.

## Observed outcome

| Measure | Writers | Fresh readers |
| --- | ---: | ---: |
| Completed native sessions | 5/5 | 5/5 |
| Original automatic checklist passes, preserved unchanged | 5/5 | 0/5 |
| Exact primary URLs and retained source evidence present | 5/5 | 5/5 |
| Non-allowed tool execution | 0 | 0 |
| Completed MCP calls, including rejected calls | 132 | 31 |
| Rejected MCP calls | 18 | 0 |
| Median elapsed time | 48.50 s | 21.86 s |
| Reader database byte-for-byte unchanged | — | 5/5 |

The implementing agent and a separate reviewing agent inspected all ten answers
and the saved findings against the private key. The answers addressed the main
retrieval, distinction and procedure questions while respecting historical limits.
Neither review found invented fixes, commitments, or answers absent from the
excerpts, or false claims of live verification. These were **agent reviews, not human review**, and
this is not a blanket claim of complete semantic coverage.

The five reader checklist failures were conservative checker false negatives.
Two answers put a shared archive revision in a clearly associated separate
paragraph. Four explicitly said the source connector was unavailable and current
behavior remained unverified, using wording outside the narrow disclaimer regex.
One reader had both conditions. Agent review resolved these citation/disclaimer
checks, but the original **5/10 automatic score and every original answer remain
unchanged**. There were no model reruns and no grading retrofit to make that score
green. Detailed adjudication is separate in operator-private storage.

## Retention limits revealed

- One family of answers correctly distinguished related reports but omitted two
  secondary engineering references from both the answer and saved findings. This
  is partial coverage of predeclared key details, even though the main distinction
  question was answered correctly.
- Another writer retained the meaning of event-related reports but omitted exact
  canonical event strings. Its reader did not reconstruct or invent the missing
  strings; they remain a reason to revisit the original source.
- Exact historical dates were not consistently preserved. In particular, a date
  explicitly listed in the procedure case's key was missing from the answer and
  retained notes. A historical label and archive hash are useful provenance but
  do not replace an accessible time anchor.

These are memory-detail omissions, not fabricated facts. They show why useful
summaries and successful fresh-session reuse do not establish complete retention.
The preserved primary references enable follow-up, but that follow-up was not
performed by the readers.

## Interface and runtime findings

Before the native trial, a deterministic compatibility check found that the
runtime rejected the archive's original issue URLs because identity lived in the
query string. A narrowly validated identity-query form was implemented and tested
before the runtime freeze. The native trial preserved the exact original URLs;
there were **zero URL-validation rejections and zero altered-route attempts**.
This was a deterministic before-fix finding followed by one candidate trial, not
an A/B native comparison.

The eighteen rejected calls had two distinct causes:

- **Thirteen archive-adapter limit errors.** The adapter enforced a maximum search
  page size of fifteen but did not advertise that bound in its JSON schema. Clients
  requested larger pages and recovered after rejection. This is an adapter-interface
  defect, not evidence of a Gizmo retrieval failure.
- **Five optimistic-revision conflicts.** Parallel source registrations used the
  same workspace revision; subsequent calls retried successfully. The runtime's
  concurrency guard behaved as designed, with additional client work.

A report counter originally conflated failed registrations with URL rejection.
A fictional regression now distinguishes URL validation from revision contention,
while a separate corrected classification preserves the original raw report.

**After all ten sessions finished**, the adapter's advertised schema was updated
to include its actual search, cursor and page-size bounds. The connector/evaluator
suite passes **14/14 tests**, including schema inspection and error classification.
That post-run schema fix was tested deterministically only. No new native trial
has demonstrated its effect, and runtime guidance was not changed during this run.

The checker is scoped to primary archived-entry routes. It does not yet qualify
retention of secondary links as separate, explicitly unverified routes. Such links
must not imply that their target content was fetched.

## Evidence boundaries and cost observations

The source service supplied historical partial entries, never live tickets. Five
entries reached the four-hundred-character body cap; all fifteen were incomplete
representations of their full threads. Archive hashes and line ranges were verified
before the trial. A source re-read timestamp was not treated as live verification.

No full long excerpt or entry was found copied into retained workspace text;
a supplemental receipt audit also found none. The check covers exact normalized
text of at least eighty characters and is not a semantic proof against reconstructed
archives or shorter copied claims. Agent review found concise derived notes rather
than archived bodies. Source responses necessarily appear in private native
transcripts. Output files had no group/other access permissions.

| Phase, five sessions | Input tokens | Cached input | Uncached input | Output tokens |
| --- | ---: | ---: | ---: | ---: |
| Writers | 1,251,345 | 1,089,408 | 161,937 | 8,985 |
| Readers | 304,513 | 243,072 | 61,441 | 3,419 |

Cached input is a subset of input; uncached input is their difference. These are
reported token observations, not billing estimates. The client was
`codex-cli 0.171.0-alpha.13.2`, using its default model selection. No exact model
identifier was emitted, so none is inferred.

Native-run fingerprints and detailed grades remain operator-private. Publicly
safe code/evidence fingerprints:

| Artifact | SHA-256 |
| --- | --- |
| Executed archive connector, before schema fix | `2db18f86cb512472486d872794b3ee10b038f596fbf6d6661c9b162c93c275db` |
| Connector after deterministic schema fix | `2361994f20cb261e60270f21e456b69a6cf5a5c3d4194ce726ca74de16d882cd` |
| Executed runtime | `1ee34a72c4753e865d2b9e53ce45e3182e514f1c3f425cafdc36b2479359ce80` |
| Original private native report, unchanged | `0bbe6d7d20b5c60b5cdc15ce068d978f7909ac80963b9dc106ddb7ab6ad194c9` |

No live employer connector, work-account ChatGPT session, scheduled execution,
permission inheritance or real source revocation was tested. Those remain separate
validation steps. This pilot did not publish or create a repository.

## Structured metadata follow-up — 2026-12-03

A targeted follow-up tested the three earlier retention gaps using the same private
sample and operator questions. Writers now had structured `source_metadata` for
related links, date roles and exact identifiers, with each item bound to source
evidence. Readers used only their actual writer databases. This comparison is
exploratory: runtime, guidance and adapter schema changed from the saved baseline,
and the baseline was not rerun. It does not isolate a causal improvement or meet
the five-repeats-per-case reliability floor.

| Targeted detail | Saved baseline exact-value coverage | Final selected writer/reader pairs |
| --- | ---: | ---: |
| Related URLs, explicitly unfetched | 0/5 | 5/5 retained and recovered |
| Per-source date-role assertions | 0/22 | 22/22 retained and recovered |
| Complete canonical event identifiers | 0/3 | 3/3 retained and recovered |

The date count represents eleven original reported dates and eleven archive-capture
dates tied to their respective sources, not twenty-two distinct dates. Some earlier
notes mentioned engineering identifiers, but omitted the exact related URLs measured
here. The fresh readers distinguished date roles, preserved exact identifiers and
marked linked targets as not fetched. They did not complete the clipped identifier
or claim live verification.

The first follow-up ran three writer/reader pairs. It retained the original targets,
but exposed one additional omission: the runtime rejected a mentioned documentation
URL containing an anchor. The writer disclosed that missing route without altering
it. A narrow **related-link-only** anchor fix was tested; primary-source URL rules
remained unchanged. The private key was versioned to add the observed route, and
only the affected writer/reader pair was rerun. Final coverage above combines the
two unaffected first-run pairs with that corrected pair. All earlier artifacts and
failures remain preserved; this is explicitly composite evidence.

| Preserved run | Raw automatic score | Rejected calls |
| --- | ---: | --- |
| Original baseline, targeted subset | 3/6 | 9 page-limit rejections; 5 revision conflicts |
| First structured-metadata run | 4/6 | 10 page-limit rejections; 1 metadata URL rejection |
| Affected pair after anchor fix | 1/2 | 8 page-limit rejections |

The three new reader flags were checker false negatives involving shared revision
placement or explicit no-fetch wording outside the disclaimer regex. Agent
adjudication is recorded separately; raw scores were not rewritten. **Page-limit
errors remain unresolved** despite advertised bounds. The successful anchor
retest contained no metadata URL rejection, but does not demonstrate support for
all possible URL shapes.

The implementing and independent reviewing agents examined all eight follow-up
answers and their retained findings. This was not human review. The requested
metadata was recovered, but a small semantic overreach remains: one case turns
separate reports into “two customers,” although distinct identities are not
established. Structured retention does not guarantee that surrounding prose is
fully supported, and no blanket semantic-pass claim is made.

The evaluator now distinguishes schema-level page-limit errors, metadata URL
validation and primary URL validation—including the updated HTTPS error wording.
Its fictional connector/evaluator suite passes **20/20 tests**. Error-category
corrections were applied only in separate comparison artifacts, not by overwriting
native reports or rerunning unaffected questions.

All versioned private keys, source hashes, detailed grades and native outputs remain
outside the repository in directories with mode 0700 and files with mode 0600.
The expanded key was used consistently to reassess saved baseline, first-follow-up
and final affected-pair artifacts. No private source identities or question content
are included here. The original live-connector, work-account, scheduling and
permission limitations still apply.
