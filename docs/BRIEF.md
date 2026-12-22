# Decision brief

`tools/gizmo_brief.py brief` gathers the decisions that wait for the owner into one short list. It reads what
the other tools already record under the local root and GitHub's open pull requests (read only), and it acts
on nothing.

## What it lists

| Kind | Source | Answer | Where |
| --- | --- | --- | --- |
| `bet_stopped` | a bet the feature lane stopped or could not plan (`feature/state.json`, after the feature lane's own `reconcile` with GitHub and the review gate, on a copy) | resume with `approve-plan`, plan again with `approve-bet`, or `withdraw` | computer |
| `plan_waiting` | a plan with specifications the privacy check dropped | `approve-plan` the rest, or `withdraw` | computer |
| `pr_held` | a PR the review gate held for the owner (`held_for_owner` in `review/review-log.jsonl`) whose current head passed review (`review/state.json`); one whose later review failed, or whose new head isn't reviewed yet, is left out | merge or close | phone, or computer when it touches the schema or `ops/`, since the deploy then waits for the owner |
| `pr_unlabelled` | an open PR from the owner's own branch without `agent-ready` | merge or close | phone |
| `problem_handed_back` | a problem the fixer reported as a correct refusal or not fixable, still untriaged | `gizmo_problems.py mark` | computer |

Items are ordered by kind as listed (halted work first, then work ready to ship, unreviewed work and triage),
oldest first within a kind. At most 5 are shown; the rest are counted. The PR and problem sources are the
same ones the decision judge asks about, so where `judge/predictions.jsonl` has a prediction for an item, it
is shown as the recommendation and labelled as the judge's prediction, never its reasoning or citations.

The brief carries identifiers, titles of public pull requests, counts and reasons built from fixed
templates. It never carries record content, bet or request text, pull request bodies, fixer reports, judge
reasoning or the text of failed calls.

## Nothing proceeds by default

When the owner doesn't answer, nothing happens. A default-proceed setting is designed but switched off:
`DEFAULT_PROCEED_ENABLED = False` in the code, so a setting alone can never turn it on, and the brief has no
code that acts.

The setting would live in `brief/settings.json` in the local root:

```json
{"default_proceed": {"problem_handed_back": {"after_hours": 72}}}
```

It names a kind of item and how long the brief waits, at least 24 hours. The brief validates it and reports
it under `default_proceed` in its JSON; a kind that can't qualify is refused there.

A kind could ever qualify only if it is reversible, local and costs nothing. It must not publish, delete,
spend money or model sessions, or change permissions. Applied to today's kinds:

- `problem_handed_back` **could qualify**, and only with an answer of `expected` or `wontfix` that the
  decision judge predicted with `decide`. A triage mark is local and reversible (`gizmo_problems.py mark
  <signature> open`). It publishes nothing and spends nothing.
- `pr_held` and `pr_unlabelled` **never**: merging publishes to a public repository and deploys.
- `plan_waiting` and `bet_stopped` **never**: building spends sessions and opens public pull requests.

Turning it on would be a code change the owner merges by hand. It would need the action itself, the
judge's agreement for that source meeting the bar in [JUDGE.md](JUDGE.md), and a notice in the next brief
of what proceeded.

## Not built

There is no schedule and no delivery. A launch agent belongs under `ops/`, which is a held path. Sending the
brief to a phone is the owner's choice of channel.
