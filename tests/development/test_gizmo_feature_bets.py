"""Bets in the feature lane: approval, the planner, building the plan's steps in order, stopping a bet, the
caps and the kill switch, with the workspace, GitHub, Git and the model sessions faked."""
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import types
import unittest
from unittest import mock

import gizmo_brief as gb
import gizmo_feature as gft
import gizmo_review as gr
from test_gizmo_feature import FakeBuilder, T0, TEXT, SOURCE, saved, stream, outcome
import test_gizmo_review as tgr

BET = ("# Fictional bet\n\nAdd a `ping` tool, a `pong` tool and a `status` tool.\n\n"
       "## Success\n\nAn agent can call all three and a test proves it.\n")
BET_ID = "a1b2c3d4e5"  # what secrets.token_hex(5) returns in these tests; see test_bet_ids_reveal_nothing
BET_SOURCE = "input-" + "b" * 64
SPECS = [{"title": f"Add the {name} tool", "specification": f"Add a `{name}` tool.\n\n1. A test calls it."}
         for name in ("ping", "pong", "status")]
DIGESTS = [hashlib.sha256(gft.spec_text(s).encode()).hexdigest() for s in SPECS]
FEATURES = [gft.step_id(BET_ID, step, digest) for step, digest in enumerate(DIGESTS, 1)]
UNREADABLE_NOTE = ("Feature lane: a call to GitHub from this Mac failed (`gh auth status` shows the sign-in); no "
                   "planner or builder session starts until GitHub can be read")
NAMES = {gft.spec_text(s): name for s, name in zip(SPECS, ("ping", "pong", "status"))}


def plan_stream(specs=SPECS, kind="planned", model=gft.PLANNER["model"], used=None):
    rows = [{"type": "system", "subtype": "init", "model": model},
            {"type": "result", "subtype": "success", "num_turns": 12, "total_cost_usd": 0.5,
             "modelUsage": {m: {} for m in (used or [model])},
             "structured_output": {"outcome": kind, "specs": specs, "notes": "Three independent steps."}}]
    return "\n".join(json.dumps(r) for r in rows)


class BetBuilder(FakeBuilder):
    def __init__(self, root):
        super().__init__(root)
        self.planner_output = (0, plan_stream())
        self.flagged = lambda text: False  # which texts the privacy check flags
        self.states, self.heads = {}, 0
        self.next_pr = 60
        self.current = None
        self.gate = Gate(self)
        self.hidden, self.lookup_fails = set(), False  # GitHub's list misses these; `gh pr view` fails
        self.list_fails = False  # `gh pr list` fails
        self.shut = {}  # closed pull requests, as they were when closed, so the owner can reopen them

    def pull_requests(self):
        if self.list_fails:
            raise subprocess.CalledProcessError(1, ["gh", "pr", "list"])
        return [p for p in self.pulls if p["number"] not in self.hidden]

    def text_findings(self, texts):
        return [{"file": "text-0.md", "line": 1, "rule": "private-term"}] if any(map(self.flagged, texts)) else []

    def prepare_planner(self, bet, workdir):
        self.calls.append(("plan_prepare", bet["bet"], self.bet_text(bet)))
        return "base"

    def run_planner(self, bet, workdir):
        self.calls.append(("planner", bet["bet"]))
        return self.planner_output

    def pr_state(self, number):
        if self.lookup_fails:
            raise subprocess.CalledProcessError(1, ["gh", "pr", "view", str(number)])
        return self.states.get(number, "OPEN")

    def prepare(self, request, workdir, branch):
        self.current = request["feature"]
        return super().prepare(request, workdir, branch)

    def collect(self, workdir, branch, ref, base):
        return committed(self.current)

    def built(self):
        """The specifications the builder was given, by name, in order."""
        return [NAMES[c[3]] for c in self.calls if c[0] == "prepare"]

    def publish(self, ref, branch, title, body, labels):
        self.next_pr += 1
        self.calls.append(("publish", branch, title, body, tuple(labels)))
        self.pulls.append({"number": self.next_pr, "headRefName": branch, "title": title, "body": body,
                           "author": {"login": gr.OWNER}, "isCrossRepository": False, "baseRefName": "main",
                           "labels": [{"name": n} for n in labels], "createdAt": self.clock().isoformat(),
                           "headRefOid": self.new_head(), "files": [{"path": "src/x.py"}]})
        return self.next_pr, f"https://github.com/example/gizmo/pull/{self.next_pr}"

    def new_head(self):
        self.heads += 1
        return f"head{self.heads:04d}"

    def pr(self, number):
        return next(p for p in self.pulls if p["number"] == number)

    def push(self, number, diff=None):
        """A new commit on the pull request: a new head, and a new diff unless `diff` names an earlier one or
        the push only updated the branch (diff="same")."""
        self.pr(number)["headRefOid"] = self.new_head()
        if diff != "same":
            self.gate.diffs[number] = diff or f"diff {self.heads} for {number}"

    def review(self, verdict="pass"):
        """One pass of the real review gate (gizmo_review.run) over these pull requests, with the reviewer
        returning `verdict` for any diff it hasn't seen."""
        self.gate.clock = self.clock
        self.gate.reviewer_output = (0, tgr.stream(tgr.PASS if verdict == "pass" else tgr.FAIL))
        return [e["event"] for e in gr.run(self.gate)]

    def merge(self, number):
        self.pulls[:] = [p for p in self.pulls if p["number"] != number]
        self.states[number] = "MERGED"

    def close(self, number):
        self.shut[number] = self.pr(number)
        self.pulls[:] = [p for p in self.pulls if p["number"] != number]
        self.states[number] = "CLOSED"

    def reopen(self, number):
        self.pulls.append(self.shut.pop(number))
        self.states[number] = "OPEN"

    def unreadable(self, number):
        """GitHub can't be read for this pull request: the list misses it and `gh pr view` fails."""
        self.hidden.add(number)
        self.lookup_fails = True


class Gate(tgr.FakeGate):
    """The review gate's own run loop and files, over the builder's faked GitHub."""

    def __init__(self, builder):
        super().__init__(builder.root)
        self.b = builder

    def pull_requests(self):
        return self.b.pulls


class FakeBrief(gb.Brief):
    """The brief, reading the same faked GitHub as the builder."""

    def __init__(self, builder, github=True):
        super().__init__(root=builder.root, clock=builder.clock, github=github)
        self.b = builder

    def pull_requests(self):
        return self.b.pull_requests() if self.github else []

    def pr_state(self, number):
        return self.b.pr_state(number) if self.github else None


def committed(feature):
    return [{"sha": "c1", "message": f"Add it\n\nBuilds feature {feature}"}], ["tests/development/test_x.py"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        ids = mock.patch.object(gft.secrets, "token_hex", side_effect=[BET_ID] + [f"{n:010x}" for n in range(1, 9)])
        ids.start()
        self.addCleanup(ids.stop)
        self.b = BetBuilder(Path(self.tmp.name))
        self.b.inputs[BET_SOURCE] = saved(text=BET, kind="bet", source=BET_SOURCE)
        self.day = 0

    def approve(self, **kwargs):
        row = gft.approve_bet(self.b, BET_SOURCE, **kwargs)
        self.assertEqual(row["event"], "bet_approved", row)
        return row

    def next_day(self):
        self.day += 1
        self.b.clock = lambda d=self.day: T0 + timedelta(days=d)

    def bet(self):
        return self.b.state()["bets"][BET_ID]

    def build_next(self, feature):
        self.b.branch = committed(feature)
        row = gft.run(self.b)
        self.assertEqual((row["event"], row["feature"], row["outcome"]), ("attempted", feature, "pr"), row)
        return row["pr"]


class Approval(Base):
    def test_approval_pins_the_bet_and_needs_a_measure_of_success(self):
        self.assertEqual(self.approve()["bet"], BET_ID)
        self.assertEqual(self.b.bet_path(BET_ID).read_text(), BET)
        self.assertEqual(self.b.bet_path(BET_ID).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.bet()["status"], "approved")
        vague = "input-" + "c" * 64
        self.b.inputs[vague] = saved(text="# A bet\n\nMake it better.\n", kind="bet", source=vague)
        row = gft.approve_bet(self.b, vague)
        self.assertEqual(row["event"], "refused")
        self.assertIn("how you would know it worked", row["reasons"][0])

    def test_only_bets_are_approved_as_bets_and_requests_as_requests(self):
        self.b.inputs[SOURCE] = saved()
        self.assertEqual(gft.approve_bet(self.b, SOURCE)["event"], "refused")
        self.assertEqual(gft.approve(self.b, BET_SOURCE)["event"], "refused")

    def test_a_bet_the_privacy_check_flags_is_refused(self):
        self.b.flagged = lambda text: True
        row = gft.approve_bet(self.b, BET_SOURCE)
        self.assertEqual(row["event"], "refused")
        self.assertIn("privacy check", row["reasons"][0])
        self.assertEqual(self.b.state()["bets"], {})


class Building(Base):
    def test_a_bet_is_planned_into_three_steps_and_built_in_order(self):
        self.approve()
        row = gft.run(self.b)
        self.assertEqual((row["event"], row["outcome"], row["steps"], row["dropped"]), ("planned", "planned", 3, []))
        self.assertEqual(self.b.calls[:2], [("plan_prepare", BET_ID, BET), ("planner", BET_ID)])
        bet = self.bet()
        self.assertEqual((bet["status"], bet["steps"]), ("building", FEATURES))
        self.assertEqual(len(set(FEATURES) | {hashlib.sha256(gft.spec_text(s).encode()).hexdigest()[:10]
                                               for s in SPECS}), 6)  # never a single request's ID
        for step, feature in enumerate(FEATURES, 1):
            request = self.b.state()["requests"][feature]
            self.assertEqual((request["bet"], request["step"], request["status"]), (BET_ID, step, "planned"))
            self.assertEqual(self.b.request_path(feature).read_text(), gft.spec_text(SPECS[step - 1]))
            self.assertNotIn("Success", self.b.request_path(feature).read_text())  # the bet itself stays private
        # Each planner session is in its own ledger with its pin and cost estimate.
        record = json.loads(next((self.b.folder / "plan-ledger").glob("*/run.json")).read_text())
        self.assertEqual((record["model"], record["model_pin_honoured"], record["cost_usd_list_estimate"]),
                         (gft.PLANNER["model"], True, 0.5))
        numbers = []
        for step, feature in enumerate(FEATURES, 1):
            self.next_day()
            numbers.append(self.build_next(feature))
            body = [c for c in self.b.calls if c[0] == "publish"][-1][3]
            self.assertIn(f"step {step} of bet `{BET_ID}`", body)
            self.next_day()  # the step's pull request is open: nothing else is built
            self.assertEqual(gft.run(self.b)["event"], "idle")
            self.b.merge(numbers[-1])
        self.next_day()
        self.assertEqual(gft.run(self.b)["event"], "idle")
        self.assertEqual(self.bet()["status"], "done")
        self.assertEqual([self.b.state()["requests"][f]["status"] for f in FEATURES], ["merged"] * 3)

    def test_a_later_step_waits_for_the_earlier_one_to_merge_even_with_no_pr_open(self):
        self.approve()
        gft.run(self.b)
        self.next_day()
        first = self.build_next(FEATURES[0])
        self.b.pulls = []  # not listed, but not merged either (GitHub says OPEN): its head can't be read
        self.next_day()
        self.assertEqual(gft.run(self.b)["event"], "waiting_github")
        self.assertEqual(self.b.state()["requests"][FEATURES[1]]["status"], "planned")
        self.b.states[first] = "MERGED"
        self.assertEqual(gft.run(self.b)["feature"], FEATURES[1])

    def test_a_specification_that_fails_the_privacy_check_stops_the_plan(self):
        self.approve()
        self.b.flagged = lambda text: "pong" in text
        row = gft.run(self.b)
        self.assertEqual((row["steps"], row["dropped"][0]["step"]), (2, 2))
        self.assertIn("privacy check", row["dropped"][0]["reasons"][0])
        self.assertEqual(self.bet()["status"], "needs_approval")
        self.assertFalse(self.b.request_path(FEATURES[1]).exists())  # never stored
        self.assertTrue(any("dropped" in n for n in self.b.notes))
        self.next_day()
        self.assertEqual(gft.run(self.b)["event"], "idle")  # nothing is built until the owner approves again
        self.assertNotIn("builder", [c[0] for c in self.b.calls])
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "plan_approved")
        self.assertEqual(self.build_next(FEATURES[0]), 61)
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "refused")  # building, nothing to approve

    def test_a_plan_with_nothing_left_is_rejected(self):
        self.approve()
        self.b.flagged = lambda text: True
        gft.run(self.b)
        self.assertEqual(self.bet()["status"], "plan_rejected")
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "refused")

    def test_a_failed_step_stops_the_bet(self):
        self.approve()
        gft.run(self.b)
        self.next_day()
        self.b.session_output = (0, stream(outcome("not_built", "needs an owner decision")))
        self.assertEqual(gft.run(self.b)["outcome"], "not_built")
        self.next_day()
        self.assertEqual(gft.run(self.b)["event"], "idle")
        bet = self.bet()
        self.assertEqual((bet["status"], bet["stop_reason"]), ("stopped", "step 1: not built"))
        self.assertEqual(self.b.state()["requests"][FEATURES[1]]["status"], "planned")
        # Approving the plan again resumes the bet from the step that failed.
        self.b.session_output = (0, stream(outcome()))
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "plan_approved")
        self.assertEqual(self.build_next(FEATURES[0]), 61)

    def test_a_closed_step_stops_the_bet(self):
        self.approve()
        gft.run(self.b)
        self.next_day()
        number = self.build_next(FEATURES[0])
        self.b.pulls, self.b.states[number] = [], "CLOSED"
        self.next_day()
        gft.run(self.b)
        self.assertIn("closed without merging", self.bet()["stop_reason"])
        self.assertEqual(self.b.state()["requests"][FEATURES[1]]["status"], "planned")

    def test_a_failed_review_stops_the_bet_at_once(self):
        # Nothing revises a feature pull request, so waiting for a second review would wait for ever.
        self.approve()
        gft.run(self.b)
        self.next_day()
        number = self.build_next(FEATURES[0])
        self.assertEqual(self.b.review("fail"), ["reviewed"])
        self.next_day()
        gft.run(self.b)
        bet = self.bet()
        self.assertEqual((bet["status"], bet["stop_reason"]), ("stopped", f"step 1: review of #{number} failed"))
        self.assertEqual(bet["stopped_step"], {"step": 1, "feature": FEATURES[0], "pr": number,
                                               "head": self.b.pr(number)["headRefOid"], "cause": "review_failed"})
        self.assertTrue(any(f"review of #{number} failed" in n for n in self.b.notes))

    def test_an_unpinned_planner_session_counts_as_failed(self):
        self.approve()
        self.b.planner_output = (0, plan_stream(used=[gft.PLANNER["model"], "claude-other-1"]))
        row = gft.run(self.b)
        self.assertEqual((row["outcome"], row["reason"]), ("plan_failed", "model pin not honoured"))
        self.assertEqual((self.bet()["status"], self.bet()["steps"]), ("plan_failed", []))
        self.assertEqual(self.b.state()["requests"], {})

    def test_withdrawing_a_bet_withdraws_its_queued_steps(self):
        self.approve()
        gft.run(self.b)
        self.assertEqual(gft.withdraw(self.b, BET_ID)["event"], "withdrawn")
        self.assertEqual({self.b.state()["requests"][f]["status"] for f in FEATURES}, {"withdrawn"})
        self.next_day()
        self.assertEqual(gft.run(self.b)["event"], "idle")


CHANGED = [SPECS[1], SPECS[0], SPECS[2]]  # a replan that moves `ping` to step 2
COMMANDS = ("run", "approve_plan", "approve_bet_same", "approve_bet_changed", "replan", "withdraw")
# What the builder is given after each command (and three daily runs), for a bet whose step 1 (`ping`) has
# pull request #61, by what then happened to #61, with the real review gate's run loop reviewing it. `ping`
# is built again only when #61 was closed unmerged and the owner then resumed or planned the bet again.
NONE = ([],) * 6
BUILDING = {  # the bet was building when this happened to #61
    "unreviewed": NONE,
    "passed": NONE,
    "passed_then_branch_updated": NONE,  # same diff, new head: the gate keeps its pass (status_head)
    "failed": NONE,
    "failed_then_fixed": NONE,  # a new diff, and the gate passed it
    "failed_then_pushed": NONE,  # a new diff the gate hasn't reviewed yet
    "merged": (["pong"], ["pong"], ["pong"], ["pong"], ["pong"], []),
    "closed": ([], [], ["ping"], ["pong"], ["ping"], []),
}
STOPPED = {  # the review gate failed #61 and a run stopped the bet; then this happened to #61
    "left_alone": NONE,
    "branch_updated": NONE,  # same diff, new head: still failed
    "reverted": NONE,  # a new diff, then back to the failed one: the gate's earlier review of that diff holds
    "fixed_unreviewed": NONE,
    "fixed_passed": NONE,
    "merged": ([], ["pong"], ["pong"], ["pong"], ["pong"], []),
    "closed": ([], ["ping"], ["ping"], ["pong"], ["ping"], []),
}
NOT_BUILT = ([], ["ping"], ["ping"], ["pong"], ["ping"], [])  # step 1 was not built, so it has no pull request
# Every stored status a step with a pull request can have, crossed with every state GitHub can report next for
# that pull request: open (left open, or reopened by the owner after a close), merged (including a closed pull
# request that then merged), closed, or unknown (the list misses it and `gh pr view` fails). Merged on GitHub
# is final, so a step stored as merged has no next state. `ping` is never built while #61 is open, merged or
# unknown on GitHub, whatever was stored.
GITHUB_NEXT = {
    "pr": {  # building, #61 open and unreviewed
        "open": NONE,
        "merged": (["pong"], ["pong"], ["pong"], ["pong"], ["pong"], []),
        "closed": ([], [], ["ping"], ["pong"], ["ping"], []),
        "unknown": NONE,
    },
    "stopped": {  # #61's review failed and the bet stopped
        "open": NONE,
        "merged": ([], ["pong"], ["pong"], ["pong"], ["pong"], []),
        "closed": ([], ["ping"], ["ping"], ["pong"], ["ping"], []),
        "unknown": NONE,
    },
    "closed": {  # #61 was closed, recorded closed, and the bet stopped
        "open": NONE,
        "merged": ([], ["pong"], ["pong"], ["pong"], ["pong"], []),
        "closed": ([], ["ping"], ["ping"], ["pong"], ["ping"], []),
        "unknown": NONE,
    },
    "resumed": {  # then approve-plan set step 1 to planned, to build again
        "open": NONE,
        "merged": (["pong"], ["pong"], ["pong"], ["pong"], ["pong"], []),
        "closed": (["ping"], ["ping"], ["ping"], ["pong"], ["ping"], []),
        "unknown": NONE,
    },
    "withdrawn": {  # then the bet was withdrawn, and step 1 with it
        "open": NONE,
        "merged": ([], [], ["pong"], ["pong"], [], []),
        "closed": ([], [], ["ping"], ["pong"], [], []),
        "unknown": NONE,
    },
}


class Steps(Base):
    """A bet whose step 1 has a pull request, and what then happens to it, reviewed by the real gate."""

    def setUp(self):
        super().setUp()
        # The decision judge predicted "merge" for the first pull requests, as its rows are written today: once per
        # pull request, with no head and no kind. The brief must never show them on a later state.
        folder = self.b.root / "judge"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "predictions.jsonl").write_text("".join(
            json.dumps({"question": f"pr-{n}", "verdict": "decide", "answer": "merge", "run": f"jd-{n}"}) + "\n"
            for n in (61, 62, 63)))

    def building(self):
        self.approve()
        gft.run(self.b)
        self.next_day()
        return self.build_next(FEATURES[0])

    def stopped(self):
        number = self.building()
        self.assertEqual(self.b.review("fail"), ["reviewed"])
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.bet()["status"], "stopped")
        return number

    def happen(self, number, what):
        b = self.b
        if what == "unreviewed":
            b.push(number)
        elif what == "passed":
            b.review("pass")
        elif what == "passed_then_branch_updated":
            b.review("pass")
            b.push(number, diff="same")
            self.assertEqual(b.review("fail"), ["held_for_owner"])  # no new review: the stored pass holds
        elif what == "failed":
            b.review("fail")
        elif what in ("failed_then_fixed", "fixed_passed"):
            if what == "failed_then_fixed":
                b.review("fail")
            b.push(number)
            b.review("pass")
        elif what in ("failed_then_pushed", "fixed_unreviewed"):
            if what == "failed_then_pushed":
                b.review("fail")
            b.push(number)
        elif what == "branch_updated":
            b.push(number, diff="same")
            b.review("pass")  # the gate reviews nothing new: its fail of this diff holds
        elif what == "reverted":
            failed = b.gate.diff(number)
            b.push(number)
            b.review("pass")
            b.push(number, diff=failed)
            b.review("pass")  # nothing new to review: the earlier fail of this diff holds on the new head
        elif what == "merged":
            b.merge(number)
        elif what == "closed":
            b.close(number)

    def command(self, name):
        before = len(self.b.built())
        self.next_day()
        if name == "approve_plan":
            gft.approve_plan(self.b, BET_ID)
        elif name == "approve_bet_same":
            self.approve()
        elif name == "approve_bet_changed":
            self.b.planner_output = (0, plan_stream(CHANGED))
            self.approve()
        elif name == "replan":
            gft.replan(self.b, BET_ID)
        elif name == "withdraw":
            gft.withdraw(self.b, BET_ID)
        for _ in range(3):
            self.next_day()
            gft.run(self.b)
        return self.b.built()[before:]

    def brief_items(self):
        return {i["id"]: i for i in FakeBrief(self.b).gather()}

    def check_consistent(self, items):
        """No item recommends or offers what contradicts its own stated state: a phone action to close a pull
        request because its review failed only when the real gate's verdict on its current head is a fail; a held
        item only on a pass; no judge prediction on a pull request item made for another head or kind."""
        verdicts = self.verdicts()
        for item in items.values():
            if "review" in item["action"] and "from a phone: close #" in item["action"] or item["kind"] == "pr_failed":
                number = item.get("pr", item["subject"])
                self.assertEqual(verdicts.get(number), "fail", item)
            if item["kind"] == "pr_held":
                self.assertEqual(verdicts.get(item["subject"]), "pass", item)
            if item["kind"].startswith("pr_") and item.get("recommendation"):
                self.fail(f"a pull request item carried a prediction made for no particular head: {item}")
            self.assertNotIn("Recommendation: merge", gb.as_markdown({"generated_at": "x", "items": [item], "more": 0,
                                                                     "github": True}) if item["kind"] == "pr_failed"
                             else "")

    def check_brief(self):
        """The brief says what the state says, after the same reconcile."""
        state = self.b.state()
        bet = state["bets"][BET_ID]
        items = self.brief_items()
        self.check_consistent(items)
        item = items.get(f"bet-{BET_ID}")
        self.assertEqual(item is not None and item["kind"] == "bet_stopped", bet["status"] == "stopped", items)
        if item is not None and bet["status"] == "stopped":
            merged = sum(1 for f in bet["steps"] if state["requests"][f]["status"] == "merged")
            self.assertIn(f"; {merged} of {len(bet['steps'])} steps merged", item["reason"])
        for number, verdict in self.verdicts().items():
            listed = items.get(f"pr-{number}", {}).get("kind")
            if verdict == "pass":
                self.assertEqual(listed, "pr_held", items)
            elif verdict is None:
                self.assertIsNone(listed, items)  # the gate reviews it next; nothing for the owner yet
            else:
                named = listed == "pr_failed" or any(i.get("pr") == number for i in items.values())
                self.assertTrue(named, items)

    def verdicts(self):
        """The real gate's verdict on each open pull request GitHub lists, on its current head, read the fixer's
        way."""
        return {p["number"]: (self.b.review_of(p) or {}).get("verdict") for p in self.b.pulls
                if p["number"] not in self.b.hidden}

    def facts(self):
        """The state without the times of reads, which change on every run and are not progress."""
        state = self.b.state()
        state.pop("github_unreadable", None)  # when GitHub became unreadable is not progress either
        for request in state["requests"].values():
            for fact in (request.get("github_prs") or {}).values():
                fact.pop("read_at", None)
        return json.dumps(state, sort_keys=True)

    def check_never_silent(self):
        """Once the gate has reviewed what is open, either a run makes progress or the brief has an item for
        the bet or the pull request it waits on. No bet waits on something that will never happen in silence."""
        for _ in self.b.pulls:
            self.b.review("pass")
        before, calls = self.facts(), len(self.b.calls)
        items = self.brief_items()
        unread = {u["pr"] for u in FakeBrief(self.b).brief()["unknown"]}  # the brief says these couldn't be read
        self.next_day()
        row = gft.run(self.b)
        progressed = self.facts() != before or len(self.b.calls) != calls
        state = json.loads(before)
        bet = state["bets"][BET_ID]
        waiting_on = [gft.pr_number(state["requests"][f]) for f in bet["steps"]
                      if state["requests"][f]["status"] == "pr"]
        waiting_on += [n for f in bet["steps"] for n in gft.pr_numbers(state["requests"][f]) if n in unread]
        named = f"bet-{BET_ID}" in items or any(f"pr-{n}" in items or n in unread for n in waiting_on)
        named = named or (row["event"] == "waiting_github" and bool(unread))  # the lane waits on what the brief
        # says it couldn't read, even a pull request of a step a replan left out
        quiet_ok = bet["status"] in ("done", "withdrawn")
        self.assertTrue(progressed or named or quiet_ok, (bet["status"], waiting_on, items))
        for pr in self.b.pulls if not progressed else []:
            self.assertTrue(f"pr-{pr['number']}" in items or any(i.get("pr") == pr["number"] for i in items.values())
                            or pr["number"] in unread, (pr["number"], items))  # an open feature pull request blocks the lane: never unlisted


class StateTable(Steps):
    """Every step status crossed with what happened to its pull request and each command: what is built, what
    the brief says, that a step already on main or with its pull request open is never attempted again, and
    that no state is silent."""

    def cell(self, setup, what, name, built):
        self.setUp()
        number = setup()
        self.happen(number, what)
        self.assertEqual(self.command(name), built)
        self.check_brief()
        self.check_never_silent()

    def test_building(self):
        for what, expected in BUILDING.items():
            for name, built in zip(COMMANDS, expected):
                with self.subTest(happened=what, command=name):
                    self.cell(self.building, what, name, built)

    def test_stopped(self):
        for what, expected in STOPPED.items():
            for name, built in zip(COMMANDS, expected):
                with self.subTest(happened=what, command=name):
                    self.cell(self.stopped, what, name, built)

    def test_not_built(self):
        for name, built in zip(COMMANDS, NOT_BUILT):
            with self.subTest(command=name):
                self.setUp()
                self.approve()
                gft.run(self.b)
                self.next_day()
                self.b.session_output = (0, stream(outcome("not_built", "needs an owner decision")))
                gft.run(self.b)
                self.next_day()
                gft.run(self.b)
                self.assertEqual(self.bet()["status"], "stopped")
                self.b.session_output = (0, stream(outcome()))
                self.b.calls.clear()
                self.assertEqual(self.command(name), built)
                self.check_brief()
                self.check_never_silent()

    def closed_step(self):
        number = self.building()
        self.b.close(number)
        self.next_day()
        gft.run(self.b)
        self.assertEqual((self.bet()["status"], self.b.state()["requests"][FEATURES[0]]["status"]),
                         ("stopped", "closed"))
        return number

    def resumed(self):
        number = self.closed_step()
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "plan_approved")
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "planned")
        return number

    def withdrawn_step(self):
        number = self.resumed()
        gft.withdraw(self.b, BET_ID)
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "withdrawn")
        return number

    def next_on_github(self, number, what):
        b = self.b
        if what == "open" and number in b.shut:
            b.reopen(number)
        elif what == "merged":
            if number in b.shut:
                b.reopen(number)
            b.merge(number)
        elif what == "closed" and number not in b.shut:
            b.close(number)
        elif what == "unknown":
            b.unreadable(number)

    def test_every_stored_status_against_what_github_says_next(self):
        setups = {"pr": self.building, "stopped": self.stopped, "closed": self.closed_step,
                  "resumed": self.resumed, "withdrawn": self.withdrawn_step}
        for stored, nexts in GITHUB_NEXT.items():
            for what, expected in nexts.items():
                for name, built in zip(COMMANDS, expected):
                    with self.subTest(stored=stored, github=what, command=name):
                        self.setUp()
                        number = setups[stored]()
                        before = self.b.built().count("ping")
                        self.next_on_github(number, what)
                        self.assertEqual(self.command(name), built)
                        if what != "closed":
                            self.assertEqual(self.b.built().count("ping"), before)
                        if what == "unknown":
                            self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "refused")
                        self.check_brief()
                        self.check_never_silent()

    def test_a_step_on_main_is_never_attempted_again(self):
        number = self.building()
        self.b.merge(number)
        for name in COMMANDS[:-1] + ("approve_bet_same", "approve_bet_changed", "replan"):
            self.command(name)
            for pr in list(self.b.pulls):
                self.b.merge(pr["number"])
        self.assertEqual(self.b.built().count("ping"), 1)
        self.assertEqual(self.b.built().count("pong"), 1)


READS = ("readable", "list_misses_it", "lookup_fails", "list_fails", "no_github")


class Rebuilt(Steps):
    """A step whose pull request was closed, resumed and built again as a new pull request, crossed with whether
    GitHub can be read for the new one. Nothing about the old pull request is ever read as true of the new one,
    and nothing is decided on what couldn't be read."""

    def rebuilt(self):
        old = self.stopped()
        self.b.close(old)
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "plan_approved")
        self.next_day()
        new = self.build_next(FEATURES[0])
        self.assertNotEqual(new, old)
        request = self.b.state()["requests"][FEATURES[0]]
        self.assertIsNone(gft.github_fact(request))  # nothing about #old is read as true of #new
        self.assertEqual(request["github_prs"][str(old)]["state"], "CLOSED")  # it stays a fact about #old
        return old, new

    def test_rebuild_after_close(self):
        for read in READS:
            with self.subTest(read=read):
                self.setUp()
                old, new = self.rebuilt()
                self.next_day()
                gft.run(self.b)  # one successful read of #new, unreviewed
                as_of = gft.github_fact(self.b.state()["requests"][FEATURES[0]])["read_at"]
                notes = list(self.b.notes)
                if read in ("list_misses_it", "lookup_fails"):
                    self.b.hidden.add(new)
                    self.b.lookup_fails = read == "lookup_fails"
                self.b.list_fails = read == "list_fails"
                saved = self.facts()
                self.next_day()
                gft.run(self.b)
                unread = read in ("list_misses_it", "lookup_fails", "list_fails")
                self.assertEqual((self.bet()["status"], self.b.notes),
                                 ("building", notes + ([UNREADABLE_NOTE] if unread else [])))  # once, about GitHub
                if unread:
                    self.assertEqual(self.facts(), saved)  # nothing changed on what couldn't be read
                as_of = gft.github_fact(self.b.state()["requests"][FEATURES[0]])["read_at"]  # the last successful read
                brief = FakeBrief(self.b, github=read != "no_github")
                items = {i["id"]: i for i in brief.gather()}
                self.assertNotIn(f"bet-{BET_ID}", items)  # nothing says #new failed
                for item in items.values():
                    self.assertNotIn(f"close #{new}", item["action"])
                report = brief.brief()
                self.assertEqual(report["pulls_read"], read != "list_fails")
                if read == "readable":
                    self.assertEqual(report["unknown"], [])
                else:
                    # list_misses_it and list_fails: `gh pr view` says OPEN, with no head or verdict, and #old CLOSED.
                    # lookup_fails and no_github: #old can't be read either, so it is unknown too, as of its last read.
                    seen = self.b.state()["requests"][FEATURES[0]]["github_prs"]
                    unread = [new] if read.startswith("list") else [old, new]
                    self.assertEqual(report["unknown"], [{"pr": n, "as_of": seen[str(n)]["read_at"]} for n in unread])
                    self.assertIn(f"GitHub could not be read for #{new}; what this brief says of it is as of {as_of}",
                                  gb.as_markdown(report))

    def test_a_failed_review_of_the_new_pr_stops_the_bet_only_once_read(self):
        old, new = self.rebuilt()
        self.b.review("fail")
        self.b.hidden.add(new)
        self.b.lookup_fails = True
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.bet()["status"], "building")  # the fail is real, but it wasn't read
        self.b.hidden.clear()
        self.b.lookup_fails = False
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.bet()["stop_reason"], f"step 1: review of #{new} failed")
        item = self.brief_items()[f"bet-{BET_ID}"]
        self.assertIn(f"close #{new}", item["action"])
        self.assertIsNone(item["recommendation"])

    def test_a_judge_prediction_from_an_earlier_head_or_kind_is_never_shown(self):
        old, new = self.rebuilt()
        head = self.b.pr(new)["headRefOid"]
        with open(self.b.root / "judge" / "predictions.jsonl", "a") as handle:
            for row in ({"head": head, "kind": "pr_held"}, {"head": "head0001", "kind": "pr_failed"}):
                handle.write(json.dumps({"question": f"pr-{new}", "verdict": "decide", "answer": "merge", **row}) + "\n")
        gft.withdraw(self.b, BET_ID)
        self.b.review("fail")  # #new is now a failed feature PR with no bet to name it
        item = self.brief_items()[f"pr-{new}"]
        self.assertEqual((item["kind"], item["recommendation"]), ("pr_failed", None))
        self.check_consistent(self.brief_items())

    def test_no_publish_runs_tell_nobody_and_a_real_run_tells_once(self):
        self.building()
        self.b.review("fail")
        notes, saved = list(self.b.notes), (self.b.folder / "state.json").read_text()
        for _ in range(3):
            self.next_day()
            gft.run(self.b, publish=False)
        self.assertEqual((self.b.notes, (self.b.folder / "state.json").read_text()), (notes, saved))
        self.next_day()
        gft.run(self.b)
        self.next_day()
        gft.run(self.b)
        self.assertEqual(len([n for n in self.b.notes if "stopped" in n]), 1)
        self.assertEqual(len(self.bet()["notified"]), 1)

    def test_withdraw_reconciles_first(self):
        number = self.building()
        self.b.close(number)  # closed on GitHub; our record still says open
        self.assertEqual(gft.withdraw(self.b, FEATURES[0])["event"], "withdrawn")

    def test_a_closed_step_is_read_again_until_it_merges(self):
        number = self.building()
        self.b.close(number)
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "closed")
        looked = []
        state = self.b.pr_state
        self.b.pr_state = lambda n: looked.append(n) or state(n)
        for _ in range(2):
            self.next_day()
            gft.run(self.b)
        self.assertEqual(looked, [number, number])  # closed is not final: the owner can reopen it
        self.b.merge(number)
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "merged")
        looked.clear()
        self.next_day()
        gft.run(self.b)
        self.assertEqual(looked, [])  # merged on GitHub is the only final state

    def test_a_reopened_pull_request_is_the_step_and_its_merge_moves_the_bet_on(self):
        # The reviewer's probe: closed, recorded closed, resumed, then the owner reopens and merges the same pull
        # request. The step must never be built a second time.
        number = self.building()
        self.b.close(number)
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.bet()["status"], "stopped")
        self.b.reopen(number)
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "plan_approved")
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "pr")
        for _ in range(2):
            self.next_day()
            self.assertEqual(gft.run(self.b)["event"], "idle")  # step 1 is #number again: it waits for it
        self.b.merge(number)
        self.next_day()
        self.assertEqual(self.build_next(FEATURES[1]), number + 1)
        self.assertEqual(self.b.built(), ["ping", "pong"])

    def test_a_resumed_step_whose_closed_pull_request_then_merges_is_not_built_again(self):
        number = self.building()
        self.b.close(number)
        self.next_day()
        gft.run(self.b)
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "plan_approved")  # step 1 is planned again
        self.b.merge(number)  # before the builder got to it, #number merged on GitHub
        self.next_day()
        self.assertEqual(self.build_next(FEATURES[1]), number + 1)
        self.assertEqual(self.b.built(), ["ping", "pong"])

    def test_a_closed_pull_request_reopened_after_a_rebuild_merges_and_the_rebuild_is_not_needed(self):
        old, new = self.rebuilt()
        self.b.reopen(old)
        self.b.merge(old)
        self.next_day()
        gft.run(self.b)
        request = self.b.state()["requests"][FEATURES[0]]
        self.assertEqual((request["status"], gft.pr_number(request)), ("merged", old))

    def test_nothing_is_resumed_or_built_on_what_couldnt_be_read(self):
        number = self.building()
        self.b.close(number)
        self.next_day()
        gft.run(self.b)
        self.b.unreadable(number)
        row = gft.approve_plan(self.b, BET_ID)
        self.assertEqual(row["event"], "refused")
        self.assertIn(f"GitHub could not be read for #{number}", row["reasons"][0])
        self.assertEqual(gft.withdraw(self.b, FEATURES[0])["event"], "refused")
        self.b.lookup_fails = False
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "plan_approved")
        self.b.lookup_fails = True  # unreadable again before the builder runs
        self.next_day()
        self.assertEqual(gft.run(self.b)["event"], "waiting_github")
        self.assertEqual(self.b.built(), ["ping"])

    def test_a_bet_never_stops_on_a_step_whose_earlier_pull_request_couldnt_be_read(self):
        number = self.building()
        self.b.close(number)
        self.next_day()
        gft.run(self.b)
        gft.approve_plan(self.b, BET_ID)
        self.b.session_output = (0, stream(outcome("not_built", "needs an owner decision")))
        self.next_day()
        self.assertEqual(gft.run(self.b)["outcome"], "not_built")  # the rebuild was not built
        self.b.unreadable(number)  # and #number, which the owner may have reopened, can't be read
        notes = list(self.b.notes)
        self.next_day()
        gft.run(self.b)
        self.assertEqual((self.bet()["status"], self.b.notes), ("building", notes + [UNREADABLE_NOTE]))
        self.b.lookup_fails = False  # GitHub says it is still closed: now the bet stops
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.bet()["stop_reason"], "step 1: not built")

    def test_a_list_that_cant_be_read_builds_nothing_and_raises_nothing(self):
        self.approve()
        gft.run(self.b)
        self.b.list_fails = True
        self.next_day()
        self.assertEqual(gft.run(self.b)["event"], "waiting_github")
        self.assertEqual(self.b.built(), [])
        self.b.list_fails = False
        self.next_day()
        self.assertEqual(gft.run(self.b)["outcome"], "pr")


class Reconcile(Steps):
    def test_resuming_after_the_owner_merged_the_stopped_step_builds_the_next_one(self):
        number = self.stopped()
        self.b.merge(number)  # the owner fixed it and merged it
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "plan_approved")
        self.next_day()
        self.assertEqual(self.build_next(FEATURES[1]), number + 1)

    def test_resuming_waits_for_a_fix_then_for_its_review_then_the_merge(self):
        number = self.stopped()
        row = gft.approve_plan(self.b, BET_ID)  # nothing was pushed: resuming would only stop it again
        self.assertEqual(row["event"], "refused")
        self.assertIn(f"#{number} failed on its current head", row["reasons"][0])
        self.b.push(number)  # the owner pushes a fix
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "plan_approved")
        built = self.b.built()
        self.next_day()
        self.assertEqual(gft.run(self.b)["event"], "idle")  # step 1 waits for the gate
        self.b.review("pass")
        self.next_day()
        gft.run(self.b)
        self.assertEqual((self.b.built(), self.bet()["status"]), (built, "building"))
        self.assertEqual(self.brief_items()[f"pr-{number}"]["kind"], "pr_held")
        self.b.merge(number)
        self.next_day()
        self.assertEqual(self.build_next(FEATURES[1]), number + 1)

    def test_a_held_step_stays_held_after_its_branch_is_updated_with_the_same_diff(self):
        # The gate keys reviews by diff and records later heads as status_head; the bet must read it that way.
        number = self.building()
        self.b.review("fail")
        self.b.push(number)
        self.b.review("pass")
        self.b.push(number, diff="same")
        self.assertEqual(self.b.review("fail"), ["held_for_owner"])
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.bet()["status"], "building")
        self.assertEqual(gft.github_fact(self.b.state()["requests"][FEATURES[0]])["verdict"], "pass")
        self.assertEqual(self.brief_items()[f"pr-{number}"]["kind"], "pr_held")

    def test_a_failed_step_whose_branch_is_updated_with_the_same_diff_still_stops_the_bet(self):
        number = self.building()
        self.b.review("fail")
        self.b.push(number, diff="same")  # e.g. a merge of main into the branch
        self.b.review("pass")  # nothing new to review: the gate moves its fail to the new head
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.bet()["stop_reason"], f"step 1: review of #{number} failed")

    def test_a_stopped_step_says_what_the_owner_can_do_from_a_phone_and_at_the_computer(self):
        number = self.stopped()
        item = self.brief_items()[f"bet-{BET_ID}"]
        self.assertEqual((item["kind"], item["where"], item["pr"]), ("bet_stopped", "phone", number))
        self.assertIn(f"step 1: review of #{number} failed", item["reason"])
        self.assertIn(f"from a phone: close #{number}, or leave it open", item["action"])
        self.assertIn(f"push to #{number}, then `gizmo_feature.py approve-plan {BET_ID}`", item["action"])
        self.assertNotIn(f"pr-{number}", self.brief_items())  # one item, not two
        self.b.close(number)  # answered from the phone
        item = self.brief_items()[f"bet-{BET_ID}"]
        self.assertIn("building step 1 again", item["action"])

    def test_a_failed_feature_pr_outside_a_running_bet_is_listed(self):
        number = self.building()
        self.b.review("fail")
        gft.withdraw(self.b, BET_ID)
        item = self.brief_items()[f"pr-{number}"]
        self.assertEqual((item["kind"], item["where"]), ("pr_failed", "phone"))
        self.assertIn(f"close #{number}", item["action"])

    def test_a_bet_that_could_not_be_planned_says_the_command(self):
        self.approve()
        self.b.planner_output = (0, plan_stream([], kind="not_planned"))
        gft.run(self.b)
        item = self.brief_items()[f"bet-{BET_ID}"]
        self.assertEqual(item["action"], f"plan again: `gizmo_feature.py replan {BET_ID}`; or `withdraw {BET_ID}`")
        self.assertEqual(gft.replan(self.b, BET_ID)["event"], "bet_approved")
        self.b.planner_output = (0, plan_stream())
        self.next_day()
        self.assertEqual(gft.run(self.b)["steps"], 3)

    def test_the_brief_reads_github_not_the_local_record(self):
        number = self.stopped()
        self.b.merge(number)  # the local record still says the pull request is open
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "pr")
        item = self.brief_items()[f"bet-{BET_ID}"]
        self.assertIn("1 of 3 steps merged", item["reason"])
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "pr")  # the brief saved nothing

    def test_bet_ids_reveal_nothing_about_the_text_and_survive_reapproval(self):
        mock.patch.stopall()  # real random IDs from here on
        first = self.approve()["bet"]
        self.assertEqual(self.approve()["bet"], first)  # approving the same text again keeps its ID
        self.assertNotIn(first, hashlib.sha256(BET.encode()).hexdigest())
        other = "input-" + "d" * 64
        self.b.inputs[other] = saved(text=BET + "\nAlso a `version` tool.\n", kind="bet", source=other)
        first = gft.approve_bet(self.b, other)["bet"]
        self.assertEqual(gft.approve_bet(self.b, other)["bet"], first)  # the same text keeps its ID
        digest = hashlib.sha256((BET + "\nAlso a `version` tool.\n").encode()).hexdigest()
        self.assertNotIn(first, digest)
        self.assertRegex(first, r"^[0-9a-f]{10}$")
        self.assertNotEqual(first, self.approve()["bet"])

    def test_a_replan_never_requeues_a_merged_step(self):
        number = self.building()
        self.b.merge(number)
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "merged")
        self.approve()
        self.next_day()
        gft.run(self.b)  # the planner returns the same specifications
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "merged")
        self.assertEqual(self.bet()["steps"], FEATURES)

    def test_identical_specifications_in_one_plan_are_dropped_and_numbered_as_the_planner_did(self):
        self.b.planner_output = (0, plan_stream([SPECS[0], SPECS[1], SPECS[0]]))
        self.approve()
        row = gft.run(self.b)
        self.assertEqual(row["dropped"], [{"step": 3, "reasons": ["it repeats step 1"]}])
        self.assertEqual(self.bet()["status"], "needs_approval")
        steps = [self.b.state()["requests"][f]["step"] for f in self.bet()["steps"]]
        self.assertEqual((len(set(self.bet()["steps"])), steps), (2, [1, 2]))
        self.b.planner_output = (0, plan_stream([SPECS[0], SPECS[2]]))
        self.approve()
        self.b.flagged = lambda text: "ping" in text
        self.next_day()
        row = gft.run(self.b)
        self.assertEqual(row["dropped"], [{"step": 1, "reasons": [row["dropped"][0]["reasons"][0]]}])
        self.assertEqual([self.b.state()["requests"][f]["step"] for f in self.bet()["steps"]], [2])

    def test_the_same_text_as_a_single_request_is_a_separate_request(self):
        text = gft.spec_text(SPECS[0])
        single = "input-" + "e" * 64
        self.b.inputs[single] = saved(text=text, source=single)
        self.assertEqual(gft.approve(self.b, single)["event"], "approved")
        feature = hashlib.sha256(text.encode()).hexdigest()[:10]
        self.approve()
        self.next_day()
        gft.run(self.b)  # the planner, whose step 1 has the same text
        requests = self.b.state()["requests"]
        self.assertEqual((requests[feature]["status"], requests[feature].get("bet")), ("approved", None))
        self.assertNotEqual(FEATURES[0], feature)

    def test_a_step_with_a_pull_request_cannot_be_withdrawn_into_a_weaker_status(self):
        number = self.building()
        self.assertEqual(gft.withdraw(self.b, FEATURES[0])["event"], "refused")
        self.b.merge(number)
        self.next_day()
        gft.run(self.b)
        self.assertEqual(gft.withdraw(self.b, FEATURES[0])["event"], "refused")
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "merged")

    def test_no_publish_runs_no_planner_session(self):
        self.approve()
        row = gft.run(self.b, publish=False)
        self.assertEqual(row["event"], "idle")
        self.assertNotIn("planner", [c[0] for c in self.b.calls])
        self.assertFalse((self.b.folder / "plan-ledger").exists())
        self.assertEqual(gft.run(self.b)["event"], "planned")  # the day's planner session is still there


class Unreachable(Base):
    """GitHub out of reach for a while: told once per stretch, nothing used up, and what --no-publish sends."""

    def test_unreadable_github_is_told_once_per_stretch_and_the_stretch_ends_on_a_read(self):
        self.approve()
        gft.run(self.b)  # planned
        self.b.list_fails = True
        for _ in range(3):
            self.next_day()
            self.assertEqual(gft.run(self.b)["event"], "waiting_github")
        self.assertEqual(self.b.notes.count(UNREADABLE_NOTE), 1)
        self.assertIn("github_unreadable", self.b.state())
        self.b.list_fails = False
        self.next_day()
        self.assertEqual(gft.run(self.b)["outcome"], "pr")
        self.assertNotIn("github_unreadable", self.b.state())  # the stretch ended
        self.b.list_fails = True  # a new stretch is told again
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.b.notes.count(UNREADABLE_NOTE), 2)
        for note in self.b.notes:
            self.assertNotIn("Fictional", note)  # no record content

    def test_no_publish_sends_the_builders_own_notes_and_nothing_else(self):
        # Single requests have always been told of a failed, not built or rejected session under --no-publish.
        self.approve()
        gft.run(self.b)
        self.next_day()
        self.b.session_output = (0, stream(outcome("not_built", "needs an owner decision")))
        gft.run(self.b, publish=False)
        self.assertTrue(any("was not built" in n for n in self.b.notes), self.b.notes)
        notes = list(self.b.notes)
        self.b.list_fails = True
        self.next_day()
        gft.run(self.b, publish=False)
        self.assertEqual(self.b.notes, notes)  # no note that GitHub can't be read, and no bet event
        self.assertNotIn("github_unreadable", self.b.state())


# Each way preparing a session's checkout can fail. A clone or fetch that fails counts as GitHub out of reach only
# when GitHub also fails to answer a write-free call; when GitHub answers, the same failure is this machine's.
PREPARE_FAILURES = ("fetch_github_silent", "clone_github_silent", "fetch_local", "clone_local", "pinned_missing",
                    "pinned_changed", "local_git", "local_disk")
NETWORK = ("fetch_github_silent", "clone_github_silent")  # only these are GitHub out of reach
BUILDER_FAILURES = ("fetch_github_silent", "clone_github_silent", "fetch_local", "clone_local", "local_git",
                    "local_disk")


class GitRouter:
    """subprocess.run for the real fetch_source and prepare steps, failing as `kind` says."""

    def __init__(self, builder):
        self.b, self.kind, self.probes = builder, None, 0

    def __call__(self, args, **kwargs):
        source, kind = self.b.folder / "source", self.kind

        def done(stdout=""):
            return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")

        if args[:2] == ["git", "--version"]:
            return done("git version 2")
        if args[:2] == ["git", "ls-remote"]:  # the write-free call: answered unless GitHub is silent
            self.probes += 1
            self.assertWritesNothing(kwargs)
            if kind in NETWORK:
                raise subprocess.CalledProcessError(128, args, stderr="Could not resolve host")
            return done("abc\trefs/heads/main\n")
        if "fetch" in args:
            if kind == "fetch_github_silent":
                raise subprocess.CalledProcessError(128, args, stderr="Could not resolve host")
            if kind == "fetch_local":
                raise subprocess.CalledProcessError(
                    128, args, stderr="cannot lock ref 'refs/remotes/origin/main': No space left on device")
            return done()
        if args[:3] == ["git", "clone", "-q"] and args[3].startswith("https://"):
            if kind == "clone_github_silent":
                raise subprocess.CalledProcessError(128, args, stderr="Could not resolve host")
            if kind == "clone_local":
                raise subprocess.CalledProcessError(128, args, stderr="No space left on device")
            (source / ".git").mkdir(parents=True)
            return done()
        if "rev-parse" in args and "--verify" in args:
            if kind == "local_git":
                raise subprocess.CalledProcessError(128, args, stderr="not a git repository")
            return done("base\n")
        if "rev-parse" in args:
            return done("base\n")
        if "--no-hardlinks" in args:
            if kind == "local_disk":
                raise OSError(28, "No space left on device")
            Path(args[-1]).mkdir(parents=True, exist_ok=True)
            return done()
        if "checkout" in args:
            return done()
        raise AssertionError(f"unexpected command {args}")

    @staticmethod
    def assertWritesNothing(kwargs):
        assert "cwd" not in kwargs and kwargs.get("timeout"), kwargs  # no clone to write into, and bounded


class Prepared(Base):
    """Shared set-up for the tables below: the real fetch_source, with only Git (subprocess.run) faked."""

    def setUp(self):
        super().setUp()
        self.b.inputs[SOURCE] = saved()
        self.router = GitRouter(self.b)

    def run_lane(self, **kwargs):
        with mock.patch("subprocess.run", side_effect=self.router):
            return gft.run(self.b, **kwargs)

    def ledger(self, name="plan-ledger"):
        folder = self.b.folder / name
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def builds(self):
        return len([c for c in self.b.calls if c[0] == "builder"])

    def days(self, n):
        rows = [self.run_lane()]
        for _ in range(n - 1):
            self.next_day()
            rows.append(self.run_lane())
        return rows


class PrepareFailures(Prepared):
    """The real prepare_planner failing at each step, crossed with whether GitHub's list of pull requests can be
    read. A failed clone or fetch is GitHub out of reach only when GitHub doesn't answer either; every local
    fault, inside the fetch or not, fails the plan as it always has, with a note naming the bet, and the lane
    moves on. While the list can't be read, no planner session starts at all, as the note says."""

    def setUp(self):
        super().setUp()
        self.b.prepare_planner = types.MethodType(gft.Builder.prepare_planner, self.b)

    def start(self, kind, readable):
        self.router.kind = kind
        self.approve()
        self.assertEqual(gft.approve(self.b, SOURCE)["event"], "approved")  # a single request waits behind the bet
        if not kind or not kind.startswith("clone"):
            (self.b.folder / "source" / ".git").mkdir(parents=True)
        if kind == "pinned_missing":
            self.b.bet_path(BET_ID).unlink()
        elif kind == "pinned_changed":
            self.b.bet_path(BET_ID).write_text(BET + "\nA later edit.\n")
        self.b.list_fails = not readable

    def test_each_prepare_failure_with_github_readable_or_not(self):
        for kind in PREPARE_FAILURES:
            for readable in (True, False):
                with self.subTest(kind=kind, github_readable=readable):
                    self.setUp()
                    self.start(kind, readable)
                    first = self.days(5)[0]
                    bet = self.bet()
                    unreadable_notes = self.b.notes.count(UNREADABLE_NOTE)
                    self.assertNotIn(("planner", BET_ID), self.b.calls)
                    if not readable:  # the list can't be read: no planner session is even prepared
                        self.assertEqual((first["event"], bet["status"]), ("waiting_github", "approved"))
                        self.assertEqual((self.ledger(), self.b.planner_sessions_today()), ([], 0))
                        self.assertEqual((unreadable_notes, self.builds()), (1, 0))
                    elif kind in NETWORK:
                        step = kind.split("_")[0]
                        self.assertEqual((first["event"], first["reason"]),
                                         ("waiting_github", f"git {step} failed and GitHub did not answer"))
                        self.assertEqual(bet["status"], "approved")
                        self.assertEqual(self.ledger(), [])  # no session started: no record, ever
                        self.assertEqual(self.b.planner_sessions_today(), 0)
                        self.assertEqual(unreadable_notes, 1)  # once for the whole stretch
                        self.assertEqual(self.builds(), 0)  # GitHub is out of reach for the builder too
                    else:
                        self.assertEqual((first["event"], first["outcome"]), ("planned", "plan_failed"))
                        self.assertTrue(first["reason"].startswith("exit prepare_failed: "), first)
                        self.assertEqual(bet["status"], "plan_failed")
                        self.assertEqual(len(self.ledger()), 1)  # recorded, as a plan failure always was
                        self.assertIn(f"Bet {BET_ID}: plan failed; see feature/plan-ledger/{first['run']}",
                                      self.b.notes)
                        self.assertEqual(unreadable_notes, 0)
                        self.assertEqual(self.builds(), 1)  # the lane moves on to the request
                    # GitHub is asked only after a clone or fetch failed, never to explain a local fault elsewhere
                    self.assertEqual(self.router.probes > 0,
                                     readable and kind in NETWORK + ("fetch_local", "clone_local"))

    def test_probe_a_local_fault_inside_the_fetch_fails_the_plan(self):
        # The fetch itself fails on a full disk while GitHub answers: this machine's fault, not GitHub's.
        self.start("fetch_local", readable=True)
        rows = self.days(5)
        self.assertEqual((self.bet()["status"], rows[0]["event"], rows[1]["event"]),
                         ("plan_failed", "planned", "attempted"))
        self.assertNotIn("waiting_github", [r["event"] for r in rows])
        self.assertNotIn(UNREADABLE_NOTE, self.b.notes)
        self.assertEqual(self.builds(), 1)

    def test_probe_no_planner_session_while_the_note_says_none_starts(self):
        self.start(None, readable=False)
        row = self.run_lane()
        self.assertIn(UNREADABLE_NOTE, self.b.notes)
        self.assertEqual((row["event"], ("planner", BET_ID) in self.b.calls, self.b.planner_sessions_today()),
                         ("waiting_github", False, 0))
        self.assertNotIn("plan_prepare", [c[0] for c in self.b.calls])

    def test_probe_a_pinned_bet_changed_after_approval_never_blocks_a_queued_request(self):
        self.start("pinned_changed", readable=True)
        events = [r["event"] for r in self.days(5)]
        self.assertEqual(events[:2], ["planned", "attempted"])
        self.assertNotIn("waiting_github", events)
        self.assertEqual(len(self.ledger()), 1)
        self.assertNotIn(UNREADABLE_NOTE, self.b.notes)
        self.assertEqual(self.builds(), 1)

    def test_probe_a_run_that_raises_saves_only_the_outage_marker(self):
        self.start(None, readable=False)
        self.run_lane()  # a stretch begins; the bet waits
        self.assertIn("github_unreadable", self.b.state())
        self.b.list_fails = False  # GitHub reads again, so this run ends the stretch, and then raises
        before = json.loads((self.b.folder / "state.json").read_text())
        paths = self.b.request_path

        def fails_on_the_second(feature, seen=[]):
            seen.append(feature)
            if len(seen) == 2:
                raise RuntimeError("the disk went away halfway through storing the plan")
            return paths(feature)

        self.b.request_path = fails_on_the_second
        with self.assertRaises(RuntimeError):
            self.run_lane()
        after = json.loads((self.b.folder / "state.json").read_text())
        before.pop("github_unreadable")
        self.assertEqual(after, before)  # only the marker changed: no half-stored plan
        self.assertEqual(self.b.notes.count(UNREADABLE_NOTE), 1)


class BuilderPrepareFailures(Prepared):
    """The same rule for the builder: the real fixer prepare (gizmo_fix.Fixer.prepare, through the builder's
    refresh_source), with only Git faked and the virtual environment left out. GitHub not answering leaves the
    request approved with no ledger record and nothing used up; a local fault is a failed session, as always."""

    def setUp(self):
        super().setUp()
        self.b.prepare = types.MethodType(gft.gizmo_fix.Fixer.prepare, self.b)
        self.b.equip = lambda request, workdir: None
        self.b.workdir = lambda run_id: self.b.root / "work" / run_id

    def start(self, kind, readable):
        self.router.kind = kind
        if not kind.startswith("clone"):
            (self.b.folder / "source" / ".git").mkdir(parents=True)
        self.assertEqual(gft.approve(self.b, SOURCE)["event"], "approved")
        self.b.list_fails = not readable

    def test_each_prepare_failure_with_github_readable_or_not(self):
        for kind in BUILDER_FAILURES:
            for readable in (True, False):
                with self.subTest(kind=kind, github_readable=readable):
                    self.setUp()
                    self.start(kind, readable)
                    first = self.days(3)[0]
                    request = next(iter(self.b.state()["requests"].values()))
                    unreadable_notes = self.b.notes.count(UNREADABLE_NOTE)
                    self.assertEqual(self.builds(), 0)  # no session ran in any cell
                    if not readable or kind in NETWORK:
                        self.assertEqual((first["event"], request["status"]), ("waiting_github", "approved"))
                        if readable:
                            step = kind.split("_")[0]
                            self.assertEqual(first["reason"], f"git {step} failed and GitHub did not answer")
                        self.assertEqual((self.ledger("ledger"), self.b.sessions_today()), ([], 0))
                        self.assertEqual(unreadable_notes, 1)
                        self.assertEqual(request["attempts"], [])
                    else:
                        self.assertEqual((first["event"], first["outcome"]), ("attempted", "failed"))
                        self.assertTrue(first["reason"].startswith("exit prepare_failed: "), first)
                        self.assertEqual((request["status"], len(self.ledger("ledger"))), ("failed", 1))
                        self.assertEqual(unreadable_notes, 0)
                        self.assertTrue(any("the builder run failed" in n for n in self.b.notes), self.b.notes)

    def test_the_builder_brings_its_clone_up_to_date_through_fetch_source(self):
        self.assertEqual(gft.Builder.refresh_source.__qualname__, "Builder.refresh_source")
        with mock.patch.object(gft.Builder, "fetch_source") as fetch:
            gft.Builder(root=self.b.root).refresh_source()
        fetch.assert_called_once_with()


class Stretches(Base):
    """A stretch of unreadable GitHub starts and ends only on a call to GitHub."""

    def events(self):
        log = self.b.folder / f"{self.b.name}-log.jsonl"
        return [json.loads(line)["event"] for line in log.read_text().splitlines()]

    def test_a_run_that_reads_nothing_neither_starts_nor_ends_a_stretch(self):
        self.approve()
        self.b.list_fails = True
        gft.run(self.b)
        self.assertIn("github_unreadable", self.b.state())
        state = self.b.state()
        state["bets"], state["requests"] = {}, {}  # nothing tracked: the next run asks GitHub nothing
        self.b.save(state)
        self.b.list_fails = False
        self.next_day()
        self.assertEqual(gft.run(self.b)["event"], "idle")
        self.assertIn("github_unreadable", self.b.state())  # not ended without a read
        self.assertNotIn("github_readable", self.events())

    def test_a_run_that_reads_github_ends_the_stretch(self):
        self.approve()
        self.b.list_fails = True
        gft.run(self.b)
        self.b.list_fails = False
        self.next_day()
        gft.run(self.b)
        self.assertNotIn("github_unreadable", self.b.state())
        self.assertIn("github_readable", self.events())


class Limits(Base):
    def test_the_planner_has_its_own_daily_cap_and_building_goes_on(self):
        self.b.inputs[SOURCE] = saved()
        self.approve()
        gft.run(self.b)  # the day's planner session
        other = "input-" + "d" * 64
        self.b.inputs[other] = saved(text=BET + "\nAlso a `version` tool.\n", kind="bet", source=other)
        gft.approve_bet(self.b, other)
        gft.approve(self.b, SOURCE)
        row = gft.run(self.b)  # the planner waits; the builder builds the oldest queued work
        self.assertEqual(row["event"], "attempted")
        self.assertEqual([c for c in self.b.calls if c[0] == "planner"], [("planner", BET_ID)])
        self.assertEqual(gft.run(self.b)["event"], "waiting_open_feature_pr")

    def test_caps_come_from_settings_within_hard_bounds(self):
        self.assertEqual(self.b.caps(), {"builder_daily_cap": gft.DAILY_CAP, "planner_daily_cap": gft.PLANNER_DAILY_CAP})
        settings = self.b.folder / gft.SETTINGS_NAME
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"builder_daily_cap": 50, "planner_daily_cap": 2}))
        self.assertEqual(self.b.caps(), {"builder_daily_cap": gft.MAX_CAPS["builder_daily_cap"], "planner_daily_cap": 2})
        settings.write_text(json.dumps({"builder_daily_cap": "9", "planner_daily_cap": -1}))
        self.assertEqual(self.b.caps(), {"builder_daily_cap": gft.DAILY_CAP, "planner_daily_cap": gft.PLANNER_DAILY_CAP})
        settings.write_text("not json")
        self.assertEqual(self.b.caps()["builder_daily_cap"], gft.DAILY_CAP)

    def test_a_raised_builder_cap_builds_more_steps_a_day(self):
        settings = self.b.folder / gft.SETTINGS_NAME
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({"builder_daily_cap": 2}))
        self.approve(auto_merge=True)
        gft.run(self.b)
        first = self.build_next(FEATURES[0])
        self.b.merge(first)
        second = self.build_next(FEATURES[1])
        self.b.merge(second)
        self.assertEqual(gft.run(self.b)["event"], "waiting_daily_cap")
        self.assertEqual(self.b.calls[-1][0], "cleanup")
        self.assertEqual([c[4] for c in self.b.calls if c[0] == "publish"], [(gft.LABEL,)] * 2)

    def test_the_kill_switch_stops_planning_and_building(self):
        self.approve()
        (self.b.root / "automerge.disabled").touch()
        self.assertEqual(gft.run(self.b)["event"], "disabled")
        self.assertEqual(self.b.calls, [])
        self.assertEqual(self.bet()["status"], "approved")


class Session(unittest.TestCase):
    def test_the_planner_is_pinned_sandboxed_and_read_only(self):
        with TemporaryDirectory() as root:
            command = gft.Builder(root=root).planner_command()
        value = lambda flag: command[command.index(flag) + 1]  # noqa: E731
        self.assertEqual((value("--model"), value("--effort"), value("--max-turns")),
                         (gft.BUILDER["model"], gft.PLANNER["effort"], str(gft.PLANNER["max_turns"])))
        self.assertEqual(value("--tools"), "Read,Grep,Glob")
        self.assertEqual(value("--allowedTools"), "Read(./**),Grep(./**),Glob(./**)")
        sandbox = json.loads(value("--settings"))["sandbox"]
        self.assertTrue(sandbox["enabled"] and sandbox["failIfUnavailable"])
        self.assertEqual(sandbox["network"]["allowedDomains"], [])
        self.assertEqual(json.loads(value("--json-schema"))["properties"]["specs"]["maxItems"], gft.MAX_STEPS)
        self.assertLess(gft.PLANNER["max_turns"], gft.BUILDER["max_turns"])

    def test_single_requests_are_unchanged(self):
        self.assertEqual(gft.DAILY_CAP, 1)
        self.assertEqual(gft.request_problems(saved(), SOURCE), [])
        self.assertEqual(TEXT.count("Success"), 0)  # a request needs no measure of success


if __name__ == "__main__":
    unittest.main()
