# Operator-private archive pilot

This runner evaluates historical, capped archive entries. It does not connect to
the live source system. The repository contains only generic code and fictional
unit fixtures; samples, questions, grading keys, native transcripts, answers and
Gizmo databases must stay outside it.

The sample JSON uses schema version 1 and contains entries with an opaque
`sample_id`, original `issue_id` and exact `original_url`, archive and entry SHA-256,
archive line bounds, `archived_entry_text`, excerpt and truncation metadata.
The connector exposes search/fetch of this sample, never the operator grading key
or original filesystem path. Query-bearing identity URLs are returned unchanged.
`truncated` means incomplete thread representation; `body_cap_reached` separately
records whether the archived body reached its cap.

Five questions live in a separate operator JSON file with `question_id`, `question`
and `reader_question`. The key contains matching IDs, `expected_sample_ids` and
semantic criteria. It is read only by the evaluator and is never included in
client prompts, working directories, MCP arguments or server responses.

After operator review of the sample, key and harness:

```sh
python -m unittest discover -s evals/archive-pilot -v
python evals/archive-pilot/run.py \
  --sample /private/operator/sample.json \
  --questions /private/operator/questions.json \
  --grading-key /private/operator/grading_key.json \
  --out /private/operator/new-run-directory
```

The bounded pilot requires exactly fifteen sample entries and five questions.
Use repeated `--question-id` options to run a targeted subset while retaining the
full private question file. For a structured-metadata follow-up, a separate private
key can add `metadata_expectations` with `related_links`, `historical_dates` and
`exact_identifiers` lists. Each expectation identifies its `sample_id`; links use
`url`, dates use `role`/`value`, and identifiers use `kind`/`value`. These expectations
remain evaluator-only and must be fixed before a native run.

The follow-up guidance asks writers to use optional `source_metadata` when the
runtime offers it. All three metadata lists are supplied, with each item pointing
to its finding's `evidence_index`. Linked targets remain `not_fetched`; their URLs
are source-mentioned references, not evidence that target content was read. An
original reported date and an archive capture date have different roles. Exact
identifiers are preserved literally, without guessing clipped suffixes. The grader
checks source-specific evidence, date roles and exact values, and separately records
whether readers mention them. Answer association still requires semantic review.

Each writer starts with a new empty Gizmo database. Each reader starts a new
Codex session against its actual writer's database, with read-only Gizmo and no
archive connector. The runner creates output directories with mode 0700 and files
under umask 077. It uses ephemeral Codex sessions, ignores user config/rules,
disables shell/unified execution, web search, subagents and image tools, and
explicitly approves only the per-run MCP services. Any other tool execution
invalidates qualification. The read-only shell sandbox alone is not a data-access
boundary; tool restrictions and trace inspection are separate checks.

Automatic checks cover exact original URLs, archive revisions and source-associated
line citations, retained evidence, historical labels, prohibited tools, unchanged
reader databases and exact long-body copying across all persisted state. The
independent SQLite retention audit includes fields not returned by public retrieval,
such as candidates, correction reasons, unreferenced checks and job gaps. It is
not supplied to the model. An exact-copy check is not a general semantic detector
for reconstructed or paraphrased archives. Valid narrower line ranges are accepted;
answer hashes can be full or uniquely identified by at least twelve characters.
Cross-paragraph citation associations may require manual adjudication.

`automatic_pass` is not a final factual-quality judgment. Every answer and retained
finding must also be reviewed against the private key for distinctions, unsupported
commitments, missing excerpt answers and false live-verification claims. Tool-level
runtime URL rejections are counted separately from harness errors and behavior
failures. Neither a storage error nor a truncated excerpt authorizes fabricating a
URL, stripping its identity query, inventing a missing answer or claiming deletion.

Running this harness does not configure schedules, publish data, connect to live services, or modify the prepared source tree.

See [the exploratory report](ACCEPTANCE.md) for the observed outcomes, retained-detail gaps and grading limitations.
