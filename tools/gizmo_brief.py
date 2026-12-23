#!/usr/bin/env python3
"""The decisions that wait for the owner, as one short list.

  gizmo_brief.py brief [--json] [--no-github]   at most MAX_ITEMS decisions, most consequential first

It reads what the other tools already record under the local root and takes no action:
- bets the feature lane stopped or could not plan, and plans it cut short (feature/state.json), after the
  feature lane's own `reconcile` and `advance_bets` on a copy, so a step's pull request is judged by what
  GitHub and the review gate say now, not by the local record
- pull requests from the owner's own branches that wait for the owner (GitHub, read only), judged by the
  review gate's own record of the current head, read through gizmo_fix.Fixer.review_of, and the gate's own
  hold rule: passed and held, a feature branch whose review failed (nothing revises it), or open without the
  agent-ready label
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
RANK = {"bet_stopped": 0, "plan_waiting": 1, "pr_failed": 2, "pr_held": 3, "pr_unlabelled": 4,
        "problem_handed_back": 5}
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


DROPPED = (("privacy check", "failed the privacy check"), ("it repeats", "repeated an earlier one"),
           ("", "were empty or too long"))  # a dropped specification's reason, by its fixed template


def dropped_reason(dropped, total):
    counts = {}
    for entry in dropped:
        first = next(iter(entry.get("reasons") or [""]), "")
        label = next(label for prefix, label in DROPPED if first.startswith(prefix))
        counts[label] = counts.get(label, 0) + 1
    return (f"{len(dropped)} of {total} planned specifications were dropped: "
            + ", ".join(f"{n} {label}" for label, n in counts.items()))


def bet_items(feature_state, unknown=None, at=None):
    """`unknown` maps each step pull request GitHub couldn't be read for to its last successful read; `at` is the
    time of this read, so a failed review counts only when it was read for the current pull request now."""
    unknown = unknown or {}
    items = []
    requests = feature_state.get("requests") or {}
    for bet in (feature_state.get("bets") or {}).values():
        status, bet_id = bet.get("status"), bet.get("bet")
        steps = bet.get("steps") or []
        merged = sum(1 for f in steps if requests.get(f, {}).get("status") == "merged")
        if status == "needs_approval":
            dropped = len(bet.get("dropped") or [])
            items.append({"id": f"bet-{bet_id}", "kind": "plan_waiting", "subject": bet_id, "where": "computer",
                          "at": bet.get("approved_at"),
                          "reason": dropped_reason(bet.get("dropped") or [], dropped + len(steps)),
                          "action": f"build the other {len(steps)}: `gizmo_feature.py approve-plan {bet_id}`; "
                                    f"or `withdraw {bet_id}`"})
        elif status == "stopped":
            item = {"id": f"bet-{bet_id}", "kind": "bet_stopped", "subject": bet_id, "where": "computer",
                    "at": bet.get("stopped_at") or bet.get("approved_at"),
                    "reason": f"stopped at {bet.get('stop_reason') or 'a step'}; {merged} of {len(steps)} steps merged",
                    "action": f"resume: `gizmo_feature.py approve-plan {bet_id}`; or `withdraw {bet_id}`"}
            stopped = bet.get("stopped_step") or {}
            request = requests.get(stopped.get("feature")) or {}
            number = gizmo_feature.pr_number(request) or stopped.get("pr")
            fact = gizmo_feature.github_fact(request) or {}
            unread = gizmo_feature.waits_on(request, unknown)
            if unread:
                as_of = unknown[unread[0]] or "never"
                item.update(pr=unread[0], reason=item["reason"] + f"; #{unread[0]} could not be read now (its state is "
                                                                  f"as of {as_of}, the last successful read)",
                            action=f"look at #{unread[0]} on GitHub, then resume with `gizmo_feature.py approve-plan "
                                   f"{bet_id}`; or `withdraw {bet_id}`")
            elif request.get("status") == "merged":
                item.update(pr=number, action=f"#{number} has merged since: resume with the next step, "
                                              f"`gizmo_feature.py approve-plan {bet_id}`; or `withdraw {bet_id}`")
            elif request.get("status") == "pr" and fact.get("verdict") == "fail" and at is not None \
                    and fact.get("read_at") == at.isoformat():
                item.update(where="phone", pr=number, action=(
                    f"from a phone: close #{number}, or leave it open; at the computer: fix it and push to "
                    f"#{number}, then `gizmo_feature.py approve-plan {bet_id}`"))
            elif request.get("status") == "pr":
                item.update(pr=number, action=f"#{number} has a head the review gate hasn't failed: resume with "
                                              f"`gizmo_feature.py approve-plan {bet_id}`; or `withdraw {bet_id}`")
            elif request.get("status") == "closed":
                item["action"] = (f"resume, building step {stopped.get('step')} again: `gizmo_feature.py approve-plan "
                                  f"{bet_id}`; or `withdraw {bet_id}`")
            items.append(item)
        elif status in BET_FAILURES:
            items.append({"id": f"bet-{bet_id}", "kind": "bet_stopped", "subject": bet_id, "where": "computer",
                          "at": bet.get("approved_at"), "reason": BET_FAILURES[status],
                          "action": f"plan again: `gizmo_feature.py replan {bet_id}`; or `withdraw {bet_id}`"})
    return items


def pr_items(pulls, review_of, listed=()):
    """The owner's open pull requests that wait for the owner, judged by the review gate's own record of the
    current head (review_of, which is gizmo_fix.Fixer.review_of) and the gate's own hold rule:
    - pr_held: the gate passed the current head and holds it (hold-for-owner, a held path or a risk flag), so the
      owner merges;
    - pr_failed: a feature branch whose current head failed review. Nothing revises a feature pull request, so it
      waits for the owner; it also keeps the feature lane from building. Left out when a bet item names it.
    - pr_unlabelled: no agent-ready label, so the gate never reviews it.
    A pull request whose new head the gate hasn't reviewed yet waits for the gate, not the owner."""
    by_number = {p.get("number"): p for p in pulls}
    kinds = {}
    for pr in pulls:
        if not gizmo_review.eligible(pr):
            continue
        review = review_of(pr) or {}
        verdict = review.get("verdict")
        # review_of carries the gate's own answer (owner_hold): a risk hold counts, not only a path or the label
        if verdict == "pass" and (review.get("held") or gizmo_review.hold_labelled(pr) or gizmo_review.held_paths(pr)):
            kinds[pr["number"]] = "pr_held"
        elif verdict == "fail" and (pr.get("headRefName") or "").startswith(gizmo_feature.BRANCH_PREFIX) \
                and pr["number"] not in listed:
            kinds[pr["number"]] = "pr_failed"
    items = []
    for question in gizmo_judge.pr_questions(pulls, set(kinds)):
        number = question["subject"]
        pr, kind = by_number.get(number) or {}, kinds.get(number, "pr_unlabelled")
        computer = False
        if kind == "pr_held":
            paths = gizmo_review.held_paths(pr)
            parts = ([f"touches {len(paths)} held path(s)"] if paths else []) + \
                    (["labelled hold-for-owner"] if gizmo_review.hold_labelled(pr) else [])
            parts = parts or ["the reviewer raised a risk flag"]
            reason = "passed review; " + " and ".join(parts)
            computer = any(p.startswith(AT_COMPUTER_PATHS) for p in paths)
            action = f"merge or close #{number}" + (" (a deploy then waits for you at the computer)"
                                                    if computer else "")
        elif kind == "pr_failed":
            reason = "its current head failed review, and nothing revises a feature pull request"
            action = (f"from a phone: close #{number}, or leave it open (no other feature is built while it is); "
                      f"at the computer: fix it and push to #{number}")
        else:
            reason, action = "no agent-ready label, so not reviewed", f"merge or close #{number}"
        items.append({"id": question["id"], "kind": kind, "subject": number, "title": question.get("title") or "",
                      "where": "computer" if computer else "phone", "at": question.get("asked_at"), "reason": reason,
                      "action": action, "head": pr.get("headRefOid")})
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
    """The judge's latest prediction for the item, labelled as a prediction, or None. Never its reasoning.

    A prediction about a pull request was true of one head and one kind of decision: it is shown only when it
    records both and both match the item now. The judge's rows record neither today, so pull request items carry
    no recommendation. A problem's question ID already names the fixer run it was asked about."""
    found = [p for p in predictions if p.get("question") == item["id"]]
    if item["kind"].startswith("pr_"):
        found = [p for p in found if p.get("head") and p.get("head") == item.get("head")
                 and p.get("kind") == item["kind"]]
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

    # Raw reads, which raise when GitHub can't be read; gather reads only through gizmo_feature.read_github.
    def pull_requests(self):
        if not self.github:
            return []
        return json.loads(gizmo_judge.GitHub()("pr", "list", "--repo", REPOSITORY, "--state", "open", "--limit",
                                               "50", "--json", "number,title,author,isCrossRepository,baseRefName,"
                                                               "labels,createdAt,headRefOid,headRefName,files"))

    def pr_state(self, number):
        """MERGED, CLOSED or OPEN from GitHub, read only; None without GitHub."""
        if not self.github:
            return None
        return json.loads(gizmo_judge.GitHub()("pr", "view", str(number), "--repo", REPOSITORY, "--json",
                                               "state"))["state"]

    def review_of(self, pr):
        """The review gate's own record for the pull request's current head: the fixer's reader, read only."""
        return gizmo_fix.Fixer(root=self.root, clock=self.clock).review_of(pr)

    def feature_state(self, pulls, at):
        """feature/state.json as the feature lane would see it now: reconciled and advanced on a copy, never saved.
        `pulls` is None when the list couldn't be read. Returns it and the step pull requests GitHub couldn't be read
        for, with their last successful read."""
        state = copy.deepcopy(_json(self.root / "feature" / "state.json", {}))
        state["requests"] = state.get("requests") if isinstance(state.get("requests"), dict) else {}
        state["bets"] = state.get("bets") if isinstance(state.get("bets"), dict) else {}
        _, unknown = gizmo_feature.reconcile(state, pulls, self.pr_state, self.review_of, at)
        gizmo_feature.advance_bets(state, at, unknown)
        return state, unknown

    def gather(self):
        root = self.root
        pulls, at = gizmo_feature.read_github(self.pull_requests), self.clock()
        self.pulls_read = pulls is not None
        state, self.unknown = self.feature_state(pulls, at)
        items = bet_items(state, self.unknown, at)
        items += pr_items(pulls or [], self.review_of, {i["pr"] for i in items if i.get("pr") is not None})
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
                "pulls_read": self.pulls_read,
                "unknown": [{"pr": n, "as_of": as_of} for n, as_of in sorted(self.unknown.items())],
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
    elif report.get("pulls_read") is False:
        lines.append("GitHub's list of open pull requests could not be read now, so no pull request is listed here "
                     "and nothing is decided on one.")
    for entry in report.get("unknown") or []:
        lines.append(f"GitHub could not be read for #{entry['pr']}; what this brief says of it is as of "
                     f"{entry['as_of'] or 'no successful read'}.")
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
