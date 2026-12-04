# Bounded ontology-evolution qualification

This is the local OE-1–OE-5 qualification suite. It tests a reviewed contract change and fresh-client reuse, not the broader public longitudinal benchmark proposed in LED-228.

The frozen `oe-synthetic-001` fixtures use fictional People employment and equipment inspection history. Both begin with a single string predicate and introduce dated object-valued records. The second case exercises the same generic machinery without People-specific Core code. `fixtures.json` holds source material and reader questions; `oracle.json` holds the independently fixed expected answers. The oracle and its path never enter worker prompts, MCP context or client working directories.

Initial frozen digests:

- Fixture: `aab8f59f16398966114f4a2af4df3a3a3c4daba6c691e994b402d115470bca76`.
- Reader oracle: `28bd4d7239d54180ec29c83034cc6a1d06897c92a0f2555fc77a2ffc6327450b`.
- Independent projection-review oracle: `eb41443819cefb35140ccf9648020317fcf582e28e141243b83fb148fbbd0bcb`.

A schema change can improve structured coverage while baseline readers still answer correctly from provisional observations. Report these outcomes separately. Neither successful schema creation nor an answer-quality tie demonstrates superior knowledge utility.

## Native reader comparison

`run.py` launches fresh read-only Codex sessions first, then Claude Code sessions, with no model override. It compares matched pre-promotion and post-promotion workspaces using a frozen candidate runtime. This isolates contract evolution within that runtime; it is not a comparison against the historical runtime that lacks these tools. Preserve the pre-evolution release separately as described in the project roadmap.

An operator-side workspace map contains two disposable workspace paths per case:

```json
{
  "people-employment": {"baseline": "/private/people-before", "candidate": "/private/people-after"},
  "equipment-inspections": {"baseline": "/private/equipment-before", "candidate": "/private/equipment-after"}
}
```

Run from a Python environment with the frozen Core's dependencies and already authenticated clients:

```sh
python -m unittest discover -s evals/ontology-evolution -p 'test_*.py' -v
python evals/ontology-evolution/run.py \
  --core /private/frozen-runtime/gateway.py \
  --workspaces /private/workspaces.json \
  --out /private/new-ontology-reader-results \
  --client codex --repeats 5
```

Select `--client claude` for the second client, or omit the option to run both in that order. Five repeats per case and arm is the qualification floor; one run is exploratory. The default per-session timeout is 300 seconds. Provider-capacity failures remain incomplete runs and are included in denominators; the runner never switches providers or repeats until success. Only read tools are exposed, and workspace refs/tracked content must remain unchanged. Empty working directories, disabled built-in tools, disabled memory/hooks/user settings and explicit MCP configuration limit tool access; these controls do not prove that model context has no unrelated knowledge.

Raw outputs, prompts, tool calls and state snapshots remain outside the repository under restrictive permissions. The manifest pins runtime, fixture, oracle and runner digests. Tool results must actually contain cited claim IDs. Automated grading compares exact requested values after case/whitespace normalization and checks explicit abstention for absent facts. It does not prove semantic citation entailment: a separate review must assess the saved answer and actual source associations without rewriting the raw score.

## Native worker cycles

`scenario.py` seeds each fixture in a dedicated Git workspace, preserves a pre-promotion copy, runs the selected real native worker, and records its raw prompt/output privately. It applies a **scripted fixture review** only when deterministic preservation/coverage checks and the separate fixed projection oracle pass. The oracle checks the meaning of legacy wrap transformations and rejects unsupported predicates; post-promotion checks preserve each claim's identity, dates, provenance and value. Neither oracle is supplied to the worker; this is explicitly not a claim of human review or semantic verification. Its `workspaces.json` contains one baseline/candidate mapping per independent writer repetition and feeds the reader runner:

```sh
python evals/ontology-evolution/scenario.py \
  --runtime /private/frozen-runtime \
  --out /private/new-ontology-worker-results \
  --client codex --repeats 5
python evals/ontology-evolution/run.py \
  --core /private/frozen-runtime/gateway.py \
  --workspaces /private/new-ontology-worker-results/workspaces.json \
  --out /private/new-ontology-reader-results \
  --client codex --repeats 5
```

Using `--client claude` on the reader against Codex-produced workspaces tests cross-client reuse. A simple one-pair map instead repeats readers against the same writer state; the manifest distinguishes that narrower condition. Default worker budgets are eight jobs, 120 seconds per reasoning attempt and 300 seconds per case. There is no automatic retry, model change or promotion outside the fictional test workspace. Source-schema fit is graded independently of native answer quality.

## Worker and promotion evidence

Native reader checks alone do not qualify autonomous evolution. Qualification also needs recorded actual worker execution, reviewed proposal diffs and deterministic negative/recovery checks: genuine gap nomination, duplicate triggers, fenced claims, interruption/handoff, malformed results, stale sources/proposals, rejected bad contracts, protected corrections, authorized promotion and rollback with intervening writes. Reference-first source checks remain agent-reported unless independently verified; claim metadata must not turn structural compatibility into evidence of truth.

Do not launch an evaluation against live personal/work records, a mutable runtime or a deployment workspace. Source material in these fixtures is synthetic, and proposed promotions apply only to disposable qualification workspaces. No schedule, connector installation, public benchmark execution or publication is performed by this harness.

## Extraction smoke

`extract_smoke.py --runtime /private/frozen-runtime --out /private/new-extraction-results --client codex` starts from the original fictional source and a reviewed initial contract, without pre-seeding structured claims. It runs actual extraction and any resulting draft/evaluation jobs with the selected client and leaves the proposal unpromoted. Repeat once with `--client claude` in a separate output directory. Report these one-run extraction observations separately from five-run drafting/reader qualification and review retained values against source lines; a completed job alone is not semantic extraction acceptance.

## Recorded results

See [ACCEPTANCE.md](ACCEPTANCE.md) and [RESULTS.json](RESULTS.json) for versioned native qualification evidence and its limits. `extract_smoke.py --repeats 5` creates five independent source-only runs. `regrade.py --results /private/native-results` preserves original reports and writes separate parser-corrected reports; it never repeats native sessions or changes answer scores.
