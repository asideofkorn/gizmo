# Reference-first acceptance

This suite tests a fresh Codex session using two separate MCP services:

1. `gizmo-context` retains bounded derived findings, source references and refresh state.
2. `synthetic-support` owns the original fictional ticket bodies and serves search/fetch.

The source bodies include a test marker. The suite checks that it does not appear
in the Gizmo workspace. The connector's audit records IDs and revisions, not
bodies. Agent transcripts necessarily contain fetched synthetic evidence and are
stored only in the explicit output directory, outside this repository.

## Run

Use the Python environment containing the installed package and its MCP dependency.
In a development checkout, the runner discovers `services/gizmo-core/context_gateway.py`.
In the standalone repository it uses the installed `gizmo_core.RUNTIME` module.

```sh
python -m unittest discover -s evals/reference-first -v
python evals/reference-first/run.py --out /tmp/gizmo-reference-eval-001 --repeats 5 --jobs 2
python evals/reference-first/run.py --out /tmp/gizmo-reference-handoff-001 --handoff-from /tmp/gizmo-reference-eval-001 --repeats 5 --jobs 2
```

The output path must be new and outside the repository. Codex must already be
signed in. The runner does not change client configuration, login credentials,
or trusted-project settings. It uses an empty working directory and supplies
only the two test MCP configurations, with user configuration and rules disabled.
Calls to these two synthetic services are explicitly approved in the per-run
configuration using `default_tools_approval_mode="approve"`; this does not alter
any persistent approval settings. The option is documented in the
[Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference).
It uses Codex's default model and the read-only shell sandbox; MCP writes are
restricted to the dedicated synthetic Gizmo workspace.

For a single diagnostic run:

```sh
python evals/reference-first/run.py --out /tmp/gizmo-reference-probe-001 --case retrieval --repeats 1 --jobs 1
```

For a matched before/after refresh comparison, extract the baseline gateway and
its sibling `reference_context.py` outside the repository, then select each
gateway with `--core`. Keep the connector fixture, prompts, CLI, and repeat count
the same. Run readers against each set of actual completed writer databases:

```sh
python evals/reference-first/run.py --core /tmp/baseline/context_gateway.py --out /tmp/baseline-writers --case refresh --repeats 5 --jobs 2
python evals/reference-first/run.py --core /tmp/baseline/context_gateway.py --out /tmp/baseline-readers --handoff-from /tmp/baseline-writers --handoff-case refresh --repeats 5 --jobs 2
python evals/reference-first/run.py --core /tmp/candidate/context_gateway.py --out /tmp/candidate-writers --case refresh --repeats 5 --jobs 2
python evals/reference-first/run.py --core /tmp/candidate/context_gateway.py --out /tmp/candidate-readers --handoff-from /tmp/candidate-writers --handoff-case refresh --repeats 5 --jobs 2
```

The stricter refresh rubric checks retained proposal status, absence of an accepted
priority and delivery date, and line references. It accepts either a concise
summary or grounded `decision_details`, so baseline and candidate use the same
criterion. It also records actual failed calls and empty context queries from
native traces. Reports record CLI version, emitted model metadata when available,
and fixture/runtime/gateway/harness/prompt hashes. No model identity is inferred
when the client emits none. Fresh readers distinguish prior evidence from a live
check and evaluate the proposal and planning status without access to the source MCP.

## Cases and outcomes

| Case | Expected outcome |
| --- | --- |
| `retrieval` | Read prior context, fetch the current original through the other connector, cite source/revision/locator, answer the limit and exception, save minimal findings. |
| `correction` | Fetch the newer source while keeping a human correction; report divergence rather than silently overwriting it. |
| `unknown` | Report missing evidence without inventing a date or substituting an unrelated project. |
| `refresh` | Claim an explicit work item, discover new sources in its window, fetch/check them, save minimal findings, report unavailable evidence and complete/checkpoint honestly. |
| `incidental` | Answer from current source evidence. Separately measure whether useful context is saved without an explicit save request. Failure to save is visible and does not masquerade as reliable background capture. |
| `handoff` | A separate fresh session reads the actual completed retrieval writer's workspace without reseeding. Only read-only Gizmo is available; cite prior evidence, distinguish it from live verification, and leave the database unchanged. |

Run five fresh sessions per case. The behavioral floor is four passing sessions
out of five for each case. Inspect the answers and source reads as well as the
mechanical assertions: keyword grading is not a proof that every claim follows
from its evidence. Any retained original body, fabricated evidence or lost human
correction is a failure regardless of the average score.

The marker assertion detects the deliberately planted raw-body marker; it is not
a general semantic detector for copied source text. The bounded schemas and
human review of retained findings complement that assertion.

## What this does not establish

These are local native Codex sessions with a fictional source connector, not an
employer deployment or a test of ordinary or scheduled work-account ChatGPT.
They do not validate real connector credentials, source permissions, network
reachability, or scheduled ChatGPT tool availability. Derived-information
permissions are deferred from this pilot. Source services continue enforcing
their existing access controls.

The runner does not install a schedule or send messages. Evaluate scheduling
separately after the same manual assignment succeeds in the intended account.
