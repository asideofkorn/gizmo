# Local MCP retrieval comparison — 2026-12-05

The candidate preserves all 275 baseline evidence checks and reduces the expensive
study queries from about 5.9 seconds to 321–325 ms warm. It also moves the decisive
natural-language evidence from rank 3 to rank 1. Lightweight reads pay for the
snapshot fence; payload sizes do not uniformly fall. These are bounded local
results, not production percentiles or proof of agent-answer quality.

## Source, method and reproducibility

Development source: the earlier private development repository, branch
`feat/led224-mcp-performance`. Reviewed standalone source `1ae4571` was reconciled
at `604aeec`; its 110 mapped files matched byte-for-byte. Initial P1/P2 checkpoint
`eea868c` was preserved separately at `5ae8f31` (116 identical exported files).
The unoptimized arm uses that checkpoint; candidate runtime is `e1aa753` (preceded
by snapshot reuse `46a9947`, bounded reads `63452b0`, and ranking `a546cfc`).
Documentation and harness-only changes after it do not change the runtime digest.
No live installation or standalone promotion occurred.

Actual MCP SDK stdio, Python 3.12.16, MCP 1.29.0, macOS arm64 on an Apple M1 Pro
with 16 GiB memory. Eleven frozen calls use 26 fictional claims, seven captured
inputs, a contact observation, a conflict pair and a 1,200-row historical tracker.
Each arm has **five process-cold, five warm isolated, and fifteen concurrent calls
(five batches of three) per case: 275 calls**. A separate identical 275-call
candidate arm disables request metrics. Other test runs were paused during these
measurements. OS caches were not flushed. The concurrency arm measures three
outstanding requests; synchronous Git work still blocks the server event loop.

Client time starts at `call_tool`, after server startup/initialization, and excludes
answer generation. Server time observes SDK dispatch through response readiness;
queue, transport and wire bytes remain unknown. Byte counts are serialized SDK
results, not billed tokens. Inclusive phase times overlap. The frozen baseline
omits first-call schema metadata setup from its server timer; the candidate includes
and labels it. Client measurements include that work in both arms. Other later
metric refinements add terminal robustness and content minimization.

The original oracle was authored from fictional sources before optimization.
Version 2 strengthened exact value/citation binding using source-creation receipts
before the accepted pair; it was not learned from candidate output. Fixture refs,
initial calls and oracle are identical across all three arms. This is a development
fixture, not a blinded held-out evaluation. `fixtures/synthetic.bundle` and its
manifest preserve the exact replay; see README for restore/run commands. The
preliminary run overlapped other work and is retained separately, excluded here.

No p95 or p99 is reported: each case/mode has only 5 or 15 samples. The proposed
100-ms exact-lookup p95 target is not established. No index was added: the measured
bottleneck was repeated verification, and larger-corpus/index value remains open.

## Warm isolated results

All values are medians, **n=5 per cell**. Paired values are baseline → candidate.
“Loads” means actual state loads, distinct from logical read requests.

| Case | Client ms | Server ms | Git calls | Loads | Result bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| discovery | 62.9 → 92.4 | 60.8 → 90.4 | 4 → 6 | 1 → 1 | 1,269 → 1,269 |
| natural | 5,893.8 → 320.6 | 5,891.6 → 318.4 | 400 → 21 | 54 → 2 | 14,223 → 15,526 |
| exact | 5,923.4 → 321.6 | 5,921.3 → 319.6 | 400 → 21 | 54 → 2 | 4,119 → 4,466 |
| expansion | 388.3 → 330.2 | 386.1 → 328.1 | 26 → 22 | 3 → 2 | 2,796 → 3,859 |
| ambiguity | 5,968.3 → 324.6 | 5,965.8 → 322.2 | 400 → 21 | 54 → 2 | 54,505 → 10,306 |
| missing | 253.6 → 281.4 | 251.6 → 279.2 | 17 → 19 | 2 → 2 | 1,065 → 1,555 |
| contacts | 249.2 → 284.9 | 247.2 → 282.7 | 17 → 19 | 2 → 2 | 2,217 → 2,603 |
| large | 390.6 → 333.7 | 387.9 → 330.9 | 26 → 22 | 3 → 2 | 193,547 → 194,616 |
| recovery | 263.2 → 283.8 | 261.2 → 281.7 | 17 → 19 | 2 → 2 | 2,079 → 2,569 |
| saved_recipe | 394.0 → 331.6 | 391.9 → 328.9 | 26 → 22 | 3 → 2 | 2,701 → 3,764 |
| reference | 384.7 → 331.8 | 382.6 → 329.4 | 26 → 22 | 3 → 2 | 2,719 → 3,782 |

Study-query Git work falls **400 → 21**, state loads **54 → 2**, and blob reads
**106 → 8**, with all source/conflict checks retained before ranking. Requests
reuse source checks 22 times in this fixture. No cache survives the request.
Natural/exact latency falls about **94.6%**. Ordinary discovery grows **46.9%**
(29.5 ms), contacts **14.4%** (35.8 ms), and missing evidence **11.0%** (27.8 ms),
principally from the two extra Git calls used to fence the snapshot. This is an
explicit consistency cost, not a universal speedup.

## Process-cold and concurrent results

Client medians; process-cold n=5, concurrent n=15 per arm. Process-cold means a
fresh server process, not cold disk caches. Concurrent latency includes blocking
behind the other calls in a batch; it is not measured queue time.

| Case | Process-cold ms, before → after | Concurrent ms, before → after |
| --- | ---: | ---: |
| discovery | 65.5 → 97.8 | 184.3 → 274.0 |
| natural | 5,894.0 → 326.5 | 17,762.4 → 961.2 |
| exact | 5,901.3 → 326.6 | 17,794.6 → 963.5 |
| expansion | 398.3 → 334.1 | 1,156.5 → 996.0 |
| ambiguity | 5,933.7 → 324.7 | 17,947.2 → 950.8 |
| missing | 252.4 → 285.8 | 743.5 → 840.2 |
| contacts | 253.5 → 285.1 | 755.1 → 838.2 |
| large | 392.3 → 337.4 | 1,163.1 → 985.6 |
| recovery | 255.2 → 284.1 | 752.6 → 837.3 |
| saved_recipe | 393.3 → 331.3 | 1,151.6 → 984.9 |
| reference | 384.8 → 335.5 | 1,157.6 → 979.8 |

## Evidence quality and integrity

- Baseline and candidate: **275/275** source-based checks each; metrics-off:
  **275/275**. Returned evidence includes the required claim value and exact bound
  source/revision/locator for the natural and exact questions. Deliberately wrong
  citation bindings fail the oracle even when the right quote is present.
- Natural question: four candidates in both arms; decisive evidence **rank 3 → 1**.
  Exact claim stays rank 1. Ambiguity candidates **21 → 3** and bytes **54,505 →
  10,306**; the conflicting claim is still provisional, never accepted. Most other
  payloads grow because they carry scope, coverage and expansion metadata.
- Separate candidate-only actual MCP recovery: **20/20** across exact large-input
  lines, saved-recipe fallback, scoped missing evidence, and cohort/date/author
  fidelity. These calls are not substituted into the paired workload. The two-line
  passage retains historical/current-availability qualification; the full-input
  result still contains all 1,200 rows. No canonical recipe is manufactured.
- Integrity regressions cover changed/withdrawn sources, protected corrections,
  a conflict outside the search shortlist, entity merges, concurrent publication,
  cross-workspace isolation and mutation denial. A stale index file is ignored;
  there is no implemented retrieval index to invalidate. Passage bounds, stale
  revisions, leading blank lines, reference-only coverage and multi-page recovery
  are checked separately.

This does not establish broad synonym recall, semantic relevance, historical-job
adjudication, canonicalization, live source availability, model-answer accuracy,
external-host approval behavior or production-scale performance. P4/P5 remain
partial. Existing cohort/year and unknown-date contracts were reconciled and
preserved; personal claims were not migrated or repaired.

## Instrumentation overhead

Sequential same-build metrics-on/off runs, five warm samples per case per arm.
Negative differences show noise; this is not a randomized causal estimate. The
disabled mode also uses the content-free stderr fallback. Median across the eleven
per-case warm differences is **+0.69 ms**, range **−8.67 to +3.83 ms**; per-case
relative differences range **−2.56% to +1.21%**. Size-probe inclusive time across all
275 enabled attempts has median **0.082 ms**. No claim of exactly zero overhead.

| Case | Metrics on ms | Metrics off ms | Difference ms |
| --- | ---: | ---: | ---: |
| discovery | 92.43 | 91.74 | +0.69 |
| natural | 320.60 | 316.78 | +3.83 |
| exact | 321.56 | 319.14 | +2.42 |
| expansion | 330.25 | 338.91 | -8.67 |
| ambiguity | 324.60 | 324.38 | +0.22 |
| missing | 281.44 | 282.26 | -0.82 |
| contacts | 284.95 | 283.99 | +0.96 |
| large | 333.75 | 335.32 | -1.57 |
| recovery | 283.78 | 281.38 | +2.40 |
| saved_recipe | 331.58 | 329.68 | +1.90 |
| reference | 331.81 | 331.36 | +0.45 |

The sink is bounded, nonblocking and content-minimized, with a 256-record queue,
two 2-MiB files, idle expiry, explicit process-local drop counts and no durable
shutdown guarantee. Metrics never become canonical effects. Server cancellation
requires an observable cancellation notification; client-only timeout is not a
server timeout. Failure, concurrency and actual stdio terminal tests cover these
boundaries. See DR-018/LED-224 in the development source for delivery ownership.

## Regression reporting and validation

`results/comparison.json` passes the fixed latency/work/evidence gate. The coarse
alert threshold is median latency > baseline × 1.5 + 10 ms, or work > baseline ×
1.1 + 2 operations; passing it does not erase the smaller regressions above.
Injected slowdown and missing evidence are rejected independently of payload size.
Incomplete runs, changed fixture manifests and mismatched overhead builds are
rejected. Release replay is manual; no automation or external export is configured.

Baseline installed suite: **330 tests passed**. Broad candidate suite: **349
passed**. Final installed focused suite: **24 passed**; final legacy compatibility
suite: **63 passed**, including eight release checks. These overlapping suites
are not summed as distinct tests. Build identifiers and qualification details are
recorded in `results/validation.json`. That record distinguishes the broad candidate suite
from final focused checks after late compatibility/measurement fixes.

Raw counts/timings: `results/baseline.json`, `candidate.json`, `metrics-off.json`,
`comparison.json`, and `bounded.json`. No returned bodies or private diagnostic
material are included. The separate private exploratory 16.1835-second profile is
not used as a baseline or percentile here.

## Runtime and fixture identifiers

- Baseline runtime SHA-256: `e648f0c248853cb49fe5b2cf8845e4194312db714bde201166b9e9caa348139f`.
- Candidate/runtime-overhead SHA-256: `e73adb9d8e4a753d67d68f3a208ecaeb94d593ade8f57ae335634a5f2cd9968e`.
- Frozen manifest SHA-256: `de5f93b4f34190f7b962b9015974afe6da0b494ffdad00f232e6ea7d687cf75f`.
- Synthetic bundle SHA-256: `fac31379269b9908a80fdb367873f86b7cd278f045cc2a339136243d95f34fb2`.
