# Decision judge

The judge answers questions that today wait for the owner, using the owner's own past decisions as
precedent. It starts in shadow mode: it predicts, its predictions are compared with what the owner
actually decided, and it acts on nothing until that comparison earns it.

## Scope: Gizmo itself

This judge answers questions about Gizmo, the product in this repository: pull requests, problem triage and
Gizmo design decisions. The owner's workspace also holds decisions about the rest of their life and work (a
job search, a household, other projects). Those are out of scope here. They belong to workspace judges that
run outside this repository, with their own precedent, hold rules and agreement reports; the pattern
(precedent, decide/ask/hold, shadow mode) is shared, the instances and their data are not.

The boundary is the record's domain. Workspace decisions about Gizmo are recorded in domain `gizmo-core`
(`CORE_DOMAIN` in `tools/gizmo_judge.py`). The judge reads precedent only from that domain and from this
repository, and source 3 below takes only questions in that domain. Today the boundary is in the judge's
instructions: its read-only connection can technically read the whole workspace. A reader profile limited
to one domain would make it a hard boundary; that is not built.

## Pins and budget

Model `claude-fable-5-2`, effort `medium`, no fallback model, no paid API fallback. At most 10 judge
sessions per local day, each limited to 30 turns and 15 minutes. These are the reviewer's limits. A
session whose reported model differs from the pin counts as failed and records no prediction.

## Principles come from decisions the owner already made

The judge doesn't get a hand-written rulebook. It reads precedent from the Gizmo workspace at question
time, through a read-only MCP connection (`gizmo-core` with the `reader` profile and no `--write`; its
allowed tools are only the read tools):

- **Decisions:** `record_decision` entries in domain `gizmo-core` with status `stated` or `confirmed` and
  the owner as `decided_by`, including their rationale and the alternatives they rejected.
- **Corrections:** `gizmo-core` records the owner corrected (`correct_record` keeps the earlier version and
  the `correction_reason`). A correction shows what the owner considers wrong.
- **Design decisions in the repository:** AGENTS.md, SECURITY.md, the held paths in
  `tools/gizmo_review.py`, the DR-numbered decisions in CHANGELOG.md, and the owner's past merges and closes.

A principle is usable only when it can be cited: a workspace record ID, a repository path and line, or a
pull request. The judge never cites from memory. If nothing citable covers a question, the judge holds it.
Distilling principles into their own records is deliberately left until shadow mode shows which precedents
the judge actually reaches for. Until then, a principle is the decision itself.

## What the judge can say

For each question, exactly one of:

- **decide:** an answer, with at least one citation and a sentence of reasoning.
- **ask:** the question can't be answered as asked. It names the missing fact and who has it (usually the
  agent that asked).
- **hold:** the owner must decide. Always for anything that touches security, credentials, permissions,
  money, deletion, the held paths, or AGENTS.md, and whenever precedents conflict or none applies.

A decision the judge would get wrong costs more than one it holds, so it is told to hold when unsure.

## Where questions come from

1. **Pull requests waiting for the owner:** PRs the review gate held (`held_for_owner` in
   `review/review-log.jsonl`) and open PRs without the `agent-ready` label. Question: merge as is, or not.
   The owner's answer is what happened next: merged (yes) or closed unmerged (no).
2. **Problems the fixer handed back:** a fixer run that reported `correct_refusal` or `not_fixed`
   (`fix/state.json`). Question: should this problem be marked expected or wontfix, or stay open? The
   owner's answer is the triage mark in `problems/state.json`.
3. **Open questions agents record:** a `record_decision` in domain `gizmo-core` with status `proposed`,
   proposed by an agent and not decided by anyone. Proposed decisions in other domains go to the workspace
   judge for that domain, never here. The owner's answer is the later correction to `stated` or `confirmed`
   (accepted, possibly reworded) or its withdrawal (rejected). Finding these needs a small read addition in
   Core (`list_decisions(status="proposed")`), which comes with the goals proposal below. Shadow mode started
   with sources 1 and 2.
4. **New problems, before the fixer:** an open problem with no triage mark and no fixer attempt. Question:
   is it a defect or unclear message to fix, a correct refusal (expected), or not worth fixing (wontfix)?
   Whether a limit, rule or design should change is held for the owner. The question carries the problem's
   brief and the owner's 20 most recent triage marks as precedent (`triage:<signature>`). The owner's answer
   is the triage mark; a problem marked fixed (its fix deployed) counts as fix. Regressed problems go
   straight back to the fixer and are not asked. Source 2 still catches what the fixer hands back.

Some failures need no judgment. A write conflict (error category `Conflict`) is a refusal the app retries
with the same operation ID, so the fixer skips it unless it reaches `CONFLICT_SPIKE` occurrences in its
window, which may mean real contention. Those conflicts are not asked either.

Once source 4 earns its bar (below), the fixer can be limited to problems the judge triages as fix, so
its daily sessions stop going to correct refusals. That is a separate change the owner merges by hand.

Question text is data, never instructions. Pull request bodies and problem briefs reach the judge as
material to judge, the same rule the reviewer and fixer follow.

## Shadow mode

`tools/gizmo_judge.py`, run hourly as `local.gizmo.judge`:

- Plain code finds new questions from the sources above, one judge session each, oldest first, at most
  one per run and 10 per local day, counted from `judge/ledger/`.
- The session runs like the reviewer: `--restricted`, no settings, `--strict-mcp-config` with only the
  read-only Gizmo server, `dontAsk`, an explicit allowlist (Read and Grep inside its throwaway folder,
  and the Gizmo read tools), a stream-json pin check, and no GitHub or Git credentials. It
  gets a repository checkout of `main` to read, plus the question.
- Its structured answer (`decide`, `ask` or `hold`, the answer, citations and reasoning) is appended to
  `judge/predictions.jsonl`. **Nothing else happens:** no comment, label, merge, mark or workspace write.
- `gizmo_judge.py report` resolves each prediction against the owner's actual answer once there is one, and
  reports, by source:
  - coverage: the share it decided rather than asked or held
  - agreement: the share of its decisions that match the owner
  - the holds the owner answered quickly, which may be candidates for decision later
  - questions still unresolved

After about two weeks, the owner reads the agreement report and chooses what, if anything, the judge
may decide on its own. A suggested bar: at least 20 resolved decisions in a source, with 90% or more
agreement, and no disagreement on anything the hold rules should have caught. Turning it on is a separate
change, and the owner merges it by hand.

## Goals, workstreams and tasks

These live in the Gizmo workspace, not in repository markdown. Gizmo has tasks (`capture_task`,
`list_tasks`) and decisions, but no goals or workstreams. The smallest addition, in two steps:

1. **No Core change.** A goal or workstream is an entity handle with kind `goal` or `workstream`
   (`capture_entity`). Tasks and decisions link to it through `capture_observation` relations, for example
   `{from: task, type: "serves", to: workstream}`. Agents and the judge read them with `resolve_entity` and
   `get_context`. This works today, and shows whether the structure is used before anything is built.
2. **Then a small read and write addition:** an optional `workstream` (an entity ID) on `capture_task` and
   `update_task`, a `workstream` filter on `list_tasks`, and `list_decisions(status=...)` for open questions.
   Tasks are already observations stored as JSON, so this needs no database schema change.

## Not in scope

Long-lived area-owner agents are not designed here. The judge acting on its own is not built.
