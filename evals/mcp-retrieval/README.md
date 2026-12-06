# MCP retrieval regression replay

This extends the repository's synthetic evaluation facilities with a deterministic,
model-free MCP arm. It measures evidence returned by the server, not agent answers.
The source-derived oracle is authored in `benchmark.py` before any retrieval runs.
No private diagnostic text, real workspace, external trace, model call or service
configuration is used.

Install the package in a disposable Python 3.12+ environment, then:

```sh
# Exact frozen synthetic corpus used in RESULTS.md:
python evals/mcp-retrieval/benchmark.py restore --workspace /tmp/fictional-mcp-corpus
# Or create a new paired corpus with: benchmark.py prepare --workspace NEW_PATH
python evals/mcp-retrieval/benchmark.py run --workspace /tmp/fictional-mcp-corpus --samples 5 --concurrency 3 --out before.json
# Install the candidate package into the same disposable environment.
python evals/mcp-retrieval/benchmark.py run --workspace /tmp/fictional-mcp-corpus --samples 5 --concurrency 3 --out after.json
python evals/mcp-retrieval/benchmark.py run --workspace /tmp/fictional-mcp-corpus --samples 5 --no-metrics --out metrics-off.json
python evals/mcp-retrieval/report.py before.json after.json --metrics-off metrics-off.json --out comparison.json
```

Keep the prepared workspace and adjacent manifest outside the code repository.
The manifest freezes Git refs, exact initial calls and independent expected
citations/values. The runner refuses changed refs, including after the read run.
Recreating a corpus produces new Git revisions: prepare once and replay both
builds against that one corpus. Result artifacts contain counts, timings, code and
schema digests, fixture identifiers and rubric failures, never returned bodies.

Each case has five process-cold requests (first call after MCP initialization),
five warm isolated requests, and fifteen requests in batches of three. OS caches
are not flushed. No other test suite should run during a latency comparison.
Client time begins immediately before `ClientSession.call_tool`; server time
begins at the SDK's tools/call dispatch boundary. Process startup, external host
scheduling and answer generation are excluded. Recovery has its own case and is
not added to first-pass latency. p95 is suppressed below 20 samples and p99 below
100; a five-sample median and maximum are descriptive, not production percentiles.
The runner fails rather than silently accepting missing terminal metrics.

The regression gate checks evidence failures independently of size and timing,
rejects changed manifests, and alerts at a median latency increase of 50% plus
10 ms or work growth above 10% plus two operations. These are coarse release
alerts for this small corpus, not SLOs. Unit tests inject both a slowdown and a
known missing-evidence result to prove the gate fails. No automated schedule is
installed. Run this manually before a release; use the same hardware/runtime and
preserve all failed samples.

## Metric interpretation

`request_metrics.py` wraps the pinned MCP SDK dispatcher and keeps one generated
attempt ID per call, including validation errors. It records code/schema hashes,
workspace hash/profile, observed Core/Evolution revisions, inclusive named spans,
work counts, returned row counts, truncation and terminal outcomes. Inclusive
spans overlap. `dispatch_to_handler_ms` includes SDK dispatch/validation; it is
not claimed as queue wait. `queue_ms`, `transport_ms` and `wire_bytes` are unknown.
There is no retrieval index (`index_revision=null`, `index_status=not_used`).

The size probe separately serializes the SDK tool result and structured payload;
its measured cost is instrumentation overhead. Neither size is network traffic
or billed tokens. The SDK text and structured representations may duplicate data.
Routine metrics contain no arguments, result strings, source IDs, exception
messages or client-provided request IDs. Core's legacy synchronous call-log path is bypassed for actual MCP calls.
Existing usage reports consume minimized metric records; direct CLI wrappers keep
only safe count/status summaries. Historical call logs are not rewritten by this
change.

The request thread only submits to a 256-entry nonblocking queue. A daemon writes
under a nonblocking process lock to `.git/gizmo-core/metrics.jsonl` and one rotated
file, each at most 2 MiB. Files expire after seven idle days on the next write;
continuous use is bounded by size. Shutdown, contention, sink errors and queue
saturation may drop telemetry; `dropped_before` exposes process-local drops in
subsequent records. No durability guarantee or external telemetry export is
implied. Set `GIZMO_REQUEST_METRICS=off` to disable this instrumentation.

## Frozen synthetic evidence and result scope

`fixtures/synthetic.bundle` contains only Git objects constructed by this harness,
with fictional sources and fixture/Gizmo author identities. It contains no code
repository history or personal records. `fixtures/manifest.json` fixes the calls,
expected evidence and exact refs; `restore` requires a new directory and preserves
those refs without adding remote-tracking refs. `prepare` remains available for a
new corpus. Use an identical corpus for every arm of a comparison.

[RESULTS.md](RESULTS.md) records the accepted local comparison, tradeoffs and
qualification limits. Reviewed count/timing artifacts are explicitly allowlisted
for promotion. `preliminary-baseline.json` is retained only in the development
repository and is excluded from promotion and accepted latency claims.
Metrics-on/off medians are descriptive sequential measurements; they include
load noise and the disabled mode's content-free stderr fallback. They are not a
randomized causal estimate. No external host trace or production percentile is
inferred from this replay.
