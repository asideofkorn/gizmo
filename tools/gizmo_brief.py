#!/usr/bin/env python3
"""The decisions that wait for the owner, as one short list.

  gizmo_brief.py brief [--json] [--no-github]   at most MAX_ITEMS decisions, most consequential first

It reads what the other tools already record under the local root and takes no action:
- bets the feature lane stopped or could not plan, and plans it cut short (feature/state.json), after the
  feature lane's own `reconcile` and `advance_bets` on a copy, so a step's pull request is judged by what
  GitHub and the review gate say now, not by the local record
- pull requests from the owner's own branches that wait for the owner: held by the review gate
  (`held_for_owner` in review/review-log.jsonl) while the gate's latest verdict on the current head
  (review/state.json) is a pass, or open without the agent-ready label (GitHub, read only)
- problems the fixer handed back as a correct refusal or not fixable, still untriaged (fix/state.json,
  problems/state.json)
Where the decision judge has a prediction for an item (judge/predictions.jsonl, see docs/JUDGE.md), the brief
shows it as the recommendation and says it is a prediction.

Each item is answerable in a line and says whether it can be answered from a phone (merge or close a pull
request on GitHub) or needs the owner at the computer (a command on this machine). The brief carries
identifiers, the titles of public pull requests, counts and reasons built from fixed templates, never record
content, request or bet text, pull request bodies, fixer reports, judge reasoning or the text of failed calls.

Nothing proceeds when the owner doesn't answer. DEFAULT_PROCEED_ENABLED is False and the brief never acts;
docs/BRIEF.md describes the default-proceed setting that is designed but switched off, and the only kind of
item that could ever qualify (ELIGIBLE_DEFAULT_KINDS).
"""
import argparse
import copy
from datetime import datetime, timezone
import subprocess
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))  # launchd runs this with -I; siblings are trusted
import gizmo_feature  # noqa: E402
import gizmo_fix  # noqa: E402
import gizmo_judge  # noqa: E402
import gizmo_review  # noqa: E402

ROOT = gizmo_fix.ROOT
REPOSITORY = gizmo_review.REPOSITORY
MAX_ITEMS = 5
# Most consequential first: halted work, then work ready to ship, then work not yet reviewed, then triage.
RANK = {"bet_stopped": 0, "plan_waiting": 1, "pr_held": 2, "pr_unlabelled": 3, "problem_handed_back": 4}
# A held pull request touching these paths means a deploy that waits for the owner at the computer.
AT_COMPUTER_PATHS = ("src/gizmo_core/runtime/postgres_schema.sql", "ops/")
BET_FAILURES = {"stopped": "stopped", "plan_failed": "the planner session failed",
                "not_planned": "the planner could not plan it", "plan_rejected": "every specification failed the checks"}
# Default proceed: designed, switched off. Only a kind listed here could ever qualify, and turning it on is a
# code change the owner merges by hand. See docs/BRIEF.md.
DEFAULT_PROCEED_ENABLED = False
ELIGIBLE_DEFAULT_KINDS = {"problem_handed_back": ("expected", "wontfix")}
SETTINGS_NAME = "settings.json"


def now():
    return datetime.now(timezone.utc)


def _lines(path):
    try:
        text = path.read_text()
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _json(path, default):
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return default
    return value if isinstance(value, dict) else default


def bet_items(feature_state):
    items = []
    for bet in (feature_state.get("bets") or {}).values():
        status, bet_id = bet.get("status"), bet.get("bet")
        steps = bet.get("steps") or []
        merged = sum(1 for f in steps if (feature_state.get("requests") or {}).get(f, {}).get("status") == "merged")
        if status == "needs_approval":
            dropped = len(bet.get("dropped") or [])
            items.append({"id": f"bet-{bet_id}", "kind": "plan_waiting", "subject": bet_id, "where": "computer",
                          "at": bet.get("approved_at"),
                          "reason": f"{dropped} of {dropped + len(steps)} planned specifications failed the checks",
                          "action": f"build the other {len(steps)}: `gizmo_feature.py approve-plan {bet_id}`; "
                                    f"or `withdraw {bet_id}`"})
        elif status in BET_FAILURES:
            why = BET_FAILURES[status]
            if status == "stopped":
                why = f"stopped at {bet.get('stop_reason') or 'a step'}"  # fixed templates in gizmo_feature
            resume = (f"resume: `gizmo_feature.py approve-plan {bet_id}`" if status == "stopped"
                      else "plan again: `gizmo_feature.py approve-bet <its input>`")
            items.append({"id": f"bet-{bet_id}", "kind": "bet_stopped", "subject": bet_id, "where": "computer",
                          "at": bet.get("stopped_at") or bet.get("approved_at"),
                          "reason": f"{why}; {merged} of {len(steps)} steps merged",
                          "action": f"{resume}; or `withdraw {bet_id}`"})
    return items


def pr_items(pulls, review_rows, review_state):
    """Held means held now: the gate held the pull request and its latest verdict on the current head is a pass.
    One whose later review failed, or whose new head isn't reviewed yet, is the agents' to fix, not the owner's."""
    heads = {p.get("number"): p.get("headRefOid") for p in pulls}
    held = {}
    for row in review_rows:
        number = row.get("pr")
        if row.get("event") == "held_for_owner" and \
                gizmo_feature.review_of_head(review_state, heads.get(number)) == "pass":
            held[number] = row
    items = []
    for question in gizmo_judge.pr_questions(pulls, set(held)):
        number = question["subject"]
        row = held.get(number)
        if row is not None:
            paths = [p for p in row.get("paths") or [] if isinstance(p, str)]
            parts = ([f"touches {len(paths)} held path(s)"] if paths else []) + \
                    (["labelled hold-for-owner"] if row.get("label") else [])
            reason = "passed review; " + (" and ".join(parts) or "held by the review gate")
            computer = any(p.startswith(AT_COMPUTER_PATHS) for p in paths)
            kind = "pr_held"
        else:
            reason, computer, kind = "no agent-ready label, so not reviewed", False, "pr_unlabelled"
        items.append({"id": question["id"], "kind": kind, "subject": number, "title": question.get("title") or "",
                      "where": "computer" if computer else "phone", "at": question.get("asked_at"), "reason": reason,
                      "action": f"merge or close #{number}" + (" (a deploy then waits for you at the computer)"
                                                               if computer else "")})
    return items


def problem_items(fix_state, triage, ledger):
    items = []
    for question in gizmo_judge.problem_questions(fix_state, triage, ledger):
        sig = question["subject"]
        last = ((fix_state.get("attempts") or {}).get(sig) or [{}])[-1]
        outcome = {"correct_refusal": "correct refusal", "not_fixed": "can't fix it"}.get(last.get("outcome"), "")
        items.append({"id": question["id"], "kind": "problem_handed_back", "subject": sig, "where": "computer",
                      "at": question.get("asked_at"), "reason": f"the fixer reported: {outcome}",
                      "action": f"`gizmo_problems.py mark {sig} expected|wontfix|open`"})
    return items


def recommendation(item, predictions):
    """The judge's latest prediction for the item, labelled as a prediction, or None. Never its reasoning."""
    found = [p for p in predictions if p.get("question") == item["id"]]
    if not found:
        return None
    latest = found[-1]
    verdict = latest.get("verdict")
    if verdict == "decide" and isinstance(latest.get("answer"), str):
        text = f"{latest['answer']} (the decision judge's prediction, not a decision)"
    elif verdict == "hold":
        text = "the decision judge holds this for you"
    elif verdict == "ask":
        text = "the decision judge needs a missing fact first"
    else:
        return None
    return {"text": text, "verdict": verdict, "answer": latest.get("answer") if verdict == "decide" else None,
            "run": latest.get("run"), "source": "judge prediction"}


def default_proceed(settings):
    """The default-proceed setting as validated: never enabled while DEFAULT_PROCEED_ENABLED is False, and
    only ELIGIBLE_DEFAULT_KINDS could be listed. Nothing here acts; see docs/BRIEF.md."""
    configured = settings.get("default_proceed") if isinstance(settings.get("default_proceed"), dict) else {}
    accepted, refused = {}, []
    for kind, rule in configured.items():
        hours = rule.get("after_hours") if isinstance(rule, dict) else None
        if kind not in ELIGIBLE_DEFAULT_KINDS:
            refused.append({"kind": kind, "reason": "not a kind that can ever proceed without an answer"})
        elif not (isinstance(hours, int) and not isinstance(hours, bool) and hours >= 24):
            refused.append({"kind": kind, "reason": "after_hours must be a whole number of at least 24"})
        else:
            accepted[kind] = {"after_hours": hours, "answers": list(ELIGIBLE_DEFAULT_KINDS[kind])}
    return {"enabled": False if not DEFAULT_PROCEED_ENABLED else bool(accepted), "configured": accepted,
            "refused": refused, "eligible_kinds": sorted(ELIGIBLE_DEFAULT_KINDS)}


class Brief:
    """Every outside read is a method, so tests can replace it. It writes nothing."""

    def __init__(self, root=ROOT, clock=now, github=True):
        self.root = Path(root)
        self.clock = clock
        self.github = github

    def pull_requests(self):
        if not self.github:
            return []
        return json.loads(gizmo_judge.GitHub()("pr", "list", "--repo", REPOSITORY, "--state", "open", "--limit",
                                               "50", "--json", "number,title,author,isCrossRepository,baseRefName,"
                                                               "labels,createdAt,headRefOid"))

    def pr_state(self, number):
        """MERGED, CLOSED or OPEN from GitHub, read only; None without GitHub or when it can't say."""
        if not self.github:
            return None
        try:
            return json.loads(gizmo_judge.GitHub()("pr", "view", str(number), "--repo", REPOSITORY, "--json",
                                                   "state"))["state"]
        except (subprocess.CalledProcessError, OSError, ValueError, KeyError, TypeError):
            return None

    def feature_state(self, pulls, review_state, review_rows):
        """feature/state.json as the feature lane would see it now: reconciled and advanced on a copy, never saved."""
        state = copy.deepcopy(_json(self.root / "feature" / "state.json", {}))
        state["requests"] = state.get("requests") if isinstance(state.get("requests"), dict) else {}
        state["bets"] = state.get("bets") if isinstance(state.get("bets"), dict) else {}
        gizmo_feature.reconcile(state, pulls, self.pr_state, review_state, review_rows)
        gizmo_feature.advance_bets(state, self.clock())
        return state

    def gather(self):
        root = self.root
        pulls = self.pull_requests()
        review_state = _json(root / "review" / "state.json", {})
        review_rows = _lines(root / "review" / "review-log.jsonl")
        items = bet_items(self.feature_state(pulls, review_state, review_rows))
        items += pr_items(pulls, review_rows, review_state)
        items += problem_items(_json(root / "fix" / "state.json", {}), _json(root / "problems" / "state.json", {}),
                               root / "fix" / "ledger")
        predictions = _lines(root / "judge" / "predictions.jsonl")
        for item in items:
            item["recommendation"] = recommendation(item, predictions)
        return sorted(items, key=lambda i: (RANK[i["kind"]], str(i.get("at") or ""), str(i["id"])))

    def brief(self):
        items = self.gather()
        shown = items[:MAX_ITEMS]
        counts = {}
        for item in items:
            counts[item["kind"]] = counts.get(item["kind"], 0) + 1
        return {"generated_at": self.clock().isoformat(timespec="seconds"), "items": shown,
                "more": len(items) - len(shown), "counts": counts, "github": self.github,
                "default_proceed": default_proceed(_json(self.root / "brief" / SETTINGS_NAME, {}))}


def as_markdown(report):
    lines = [f"# Decisions waiting for you ({report['generated_at'][:10]})", ""]
    if not report["items"]:
        lines.append("Nothing waits for you.")
    for where, heading in (("phone", "From your phone"), ("computer", "At your computer")):
        group = [i for i in report["items"] if i["where"] == where]
        if not group:
            continue
        lines += [f"## {heading}", ""]
        for item in group:
            name = {"plan_waiting": "Plan for bet", "bet_stopped": "Bet", "problem_handed_back": "Problem"}.get(
                item["kind"], "PR #")
            label = f"{name}{item['subject']}" if name.endswith("#") else f"{name} `{item['subject']}`"
            title = f" \u201c{item['title']}\u201d" if item.get("title") else ""
            line = f"- **{label}**{title}: {item['reason']}. {item['action'][0].upper()}{item['action'][1:]}."
            if item.get("recommendation"):
                line += f" Recommendation: {item['recommendation']['text']}."
            lines.append(line)
        lines.append("")
    if report["more"]:
        lines.append(f"{report['more']} more not shown.")
    if not report["github"]:
        lines.append("Pull requests were not read (--no-github).")
    lines.append("Nothing proceeds without your answer.")
    return "\n".join(lines).rstrip() + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    briefing = sub.add_parser("brief")
    briefing.add_argument("--json", action="store_true")
    briefing.add_argument("--no-github", action="store_true", help="leave out pull requests; read nothing remote")
    args = parser.parse_args(argv)
    report = Brief(github=not args.no_github).brief()
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else as_markdown(report), end="" if not args.json else "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
