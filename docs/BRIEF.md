# Decision brief

`tools/gizmo_brief.py brief` gathers the decisions that wait for the owner into one short list. It reads what
the other tools already record under the local root and GitHub's open pull requests (read only), and it acts
on nothing.

## What it lists

| Kind | Source | Answer | Where |
| --- | --- | --- | --- |
| `bet_stopped` | a bet the feature lane stopped or could not plan (`feature/state.json`, after the feature lane's own `reconcile` with GitHub and the review gate, on a copy) | resume with `approve-plan`, plan again with `replan <bet>`, or `withdraw`; for a step whose review failed: close its PR or leave it (phone), or fix and push, then `approve-plan` (computer) | phone when a step's review failed, otherwise computer |
| `plan_waiting` | a plan with specifications the privacy check dropped | `approve-plan` the rest, or `withdraw` | computer |
| `pr_failed` | a feature PR (`feature/` branch) whose current head failed review and that no bet item names; nothing revises it, and no other feature is built while it is open | close it or leave it (phone), or fix and push (computer) | phone |
| `pr_held` | a PR whose current head the review gate passed, and that the gate holds by its own rule (`hold-for-owner`, or a held path); the gate's verdict is read through `gizmo_fix.Fixer.review_of`, so a branch updated with an unchanged diff stays held, and a new head the gate hasn't reviewed waits for the gate | merge or close | phone, or computer when it touches the schema or `ops/`, since the deploy then waits for the owner |
| `pr_unlabelled` | an open PR from the owner's own branch without `agent-ready` | merge or close | phone |
| `problem_handed_back` | a problem the fixer reported as a correct refusal or not fixable, still untriaged | `gizmo_problems.py mark` | computer |

Items are ordered by kind as listed (halted work first, then work ready to ship, unreviewed work and triage),
oldest first within a kind. At most 5 are shown; the rest are counted. The PR and problem sources are the
same ones the decision judge asks about, so where `judge/predictions.jsonl` has a prediction for an item, it
is shown as the recommendation and labelled as the judge's prediction, never its reasoning or citations.
A prediction is a fact about one pull request at one head and one kind of decision: on a PR item it is shown
only when the prediction records the head and the kind and both match the item now. The judge's rows record
neither today (they would need `head` and `kind`, a change to `tools/gizmo_judge.py`), so PR items carry no
recommendation; a problem's question ID already names the fixer run it was asked about.

Unknown is never a state. Every GitHub call the brief makes goes through the feature lane's `read_github`, so
a failed call is unknown, never an error. When GitHub can't be read for a bet step's pull request (offline,
`--no-github`, a failed lookup), the brief decides nothing on it and says, for each such pull request, that
what it says is as of the last successful read, with its time. When the list of open pull requests can't be
read, the brief lists no pull request and says so (`pulls_read: false` in `--json`). A step's pull request is
read whatever the step's stored status, so a closed one the owner reopened or merged shows as it is now.

The brief carries identifiers, titles of public pull requests, counts and reasons built from fixed
templates. It never carries record content, bet or request text, pull request bodies, fixer reports, judge
reasoning or the text of failed calls.

## Notifications from the feature lane

The brief is the list; the feature lane's notifications are what reaches the owner between briefs.
- A bet that stops or finishes is told once, recorded on the bet, never again on later runs.
- When GitHub can't be read, the owner is told once per stretch, not once per run. The stretch starts and
  ends only on a call to GitHub: it ends at the first run that reads GitHub again, and a run that asks GitHub
  nothing, because nothing is tracked, leaves it as it is. Only a failed call to GitHub counts: the list of pull
  requests or a lookup of one (whatever the reason, an expired `gh` sign-in or no `gh` at all, since the lane
  then can't know GitHub's state), or a session's clone or fetch from GitHub when GitHub also fails to answer a
  call that writes nothing on this machine. The note names no cause it can't know; `gh auth status` shows the
  sign-in. No planner or builder session starts meanwhile: a bet waiting for its planner and a request waiting
  for the builder stay approved, and no record is written or counted toward either daily cap. A clone or fetch
  that fails while GitHub answers is this machine's fault (a full disk, a stale ref lock, a broken remote), and
  so is any other failure while preparing a session (the pinned bet text missing or changed, a broken local
  clone): the plan or the build fails with a note naming the bet or request, as it always has, and the lane goes
  on to other work.
- `gizmo_feature.py run --no-publish` sends none of those: no bet event, no note that GitHub can't be read,
  and it runs no planner session. It still sends the builder's own notes on a session that failed, was not
  built, or was not published because a check rejected it, exactly as it always has for single requests.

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
- `pr_failed` **never**: closing throws away work, and leaving it open holds up the feature lane.
- `plan_waiting` and `bet_stopped` **never**: building spends sessions and opens public pull requests.

Turning it on would be a code change the owner merges by hand. It would need the action itself, the
judge's agreement for that source meeting the bar in [JUDGE.md](JUDGE.md), and a notice in the next brief
of what proceeded.

## Not built

There is no schedule and no delivery. A launch agent belongs under `ops/`, which is a held path. Sending the
brief to a phone is the owner's choice of channel.
