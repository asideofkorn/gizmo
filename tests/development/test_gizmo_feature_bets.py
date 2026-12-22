"""Bets in the feature lane: approval, the planner, building the plan's steps in order, stopping a bet, the
caps and the kill switch, with the workspace, GitHub, Git and the model sessions faked."""
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import gizmo_brief as gb
import gizmo_feature as gft
import gizmo_review as gr
from test_gizmo_feature import FakeBuilder, T0, TEXT, SOURCE, saved, stream, outcome

BET = ("# Fictional bet\n\nAdd a `ping` tool, a `pong` tool and a `status` tool.\n\n"
       "## Success\n\nAn agent can call all three and a test proves it.\n")
BET_ID = hashlib.sha256(BET.encode()).hexdigest()[:10]
BET_SOURCE = "input-" + "b" * 64
SPECS = [{"title": f"Add the {name} tool", "specification": f"Add a `{name}` tool.\n\n1. A test calls it."}
         for name in ("ping", "pong", "status")]
DIGESTS = [hashlib.sha256(gft.spec_text(s).encode()).hexdigest() for s in SPECS]
FEATURES = [gft.step_id(BET_ID, step, digest) for step, digest in enumerate(DIGESTS, 1)]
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

    def text_findings(self, texts):
        return [{"file": "text-0.md", "line": 1, "rule": "private-term"}] if any(map(self.flagged, texts)) else []

    def prepare_planner(self, bet, workdir):
        self.calls.append(("plan_prepare", bet["bet"], self.bet_text(bet)))
        return "base"

    def run_planner(self, bet, workdir):
        self.calls.append(("planner", bet["bet"]))
        return self.planner_output

    def pr_state(self, number):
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
                           "headRefOid": self.new_head()})
        return self.next_pr, f"https://github.com/example/gizmo/pull/{self.next_pr}"

    def new_head(self):
        self.heads += 1
        return f"head{self.heads:04d}"

    def push(self, number):
        """The owner or an agent pushes a new commit to the pull request: a head the gate hasn't reviewed."""
        next(p for p in self.pulls if p["number"] == number)["headRefOid"] = self.new_head()

    def review(self, number, verdict):
        """The review gate reviews the pull request's current head, in its own files as it writes them."""
        pr = next(p for p in self.pulls if p["number"] == number)
        folder = self.root / "review"
        folder.mkdir(parents=True, exist_ok=True)
        try:
            state = json.loads((folder / "state.json").read_text())
        except OSError:
            state = {"schema": 1, "reviews": {}, "noted": {}}
        at = (self.clock() + timedelta(seconds=len(state["reviews"]))).isoformat()
        state["reviews"][f"diff-{pr['headRefOid']}"] = {"verdict": verdict, "review_id": f"rv-{len(state['reviews'])}",
                                                        "head": pr["headRefOid"], "at": at}
        (folder / "state.json").write_text(json.dumps(state))
        rows = [{"event": "reviewed", "pr": number, "verdict": verdict}]
        if verdict == "pass" and any(l["name"] == gr.HOLD_LABEL for l in pr["labels"]):
            rows.append({"event": "held_for_owner", "pr": number, "paths": [], "label": True})
        with open(folder / "review-log.jsonl", "a") as log:
            log.write("".join(json.dumps(r) + "\n" for r in rows))

    def merge(self, number):
        self.pulls = [p for p in self.pulls if p["number"] != number]
        self.states[number] = "MERGED"

    def close(self, number):
        self.pulls = [p for p in self.pulls if p["number"] != number]
        self.states[number] = "CLOSED"


class FakeBrief(gb.Brief):
    """The brief, reading the same faked GitHub as the builder."""

    def __init__(self, builder):
        super().__init__(root=builder.root, clock=builder.clock)
        self.b = builder

    def pull_requests(self):
        return self.b.pulls

    def pr_state(self, number):
        return self.b.pr_state(number)


def committed(feature):
    return [{"sha": "c1", "message": f"Add it\n\nBuilds feature {feature}"}], ["tests/development/test_x.py"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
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
        self.b.pulls = []  # not listed, but not merged either (GitHub says OPEN)
        self.next_day()
        self.assertEqual(gft.run(self.b)["event"], "idle")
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

    def test_a_step_that_fails_review_twice_stops_the_bet(self):
        self.approve()
        gft.run(self.b)
        self.next_day()
        number = self.build_next(FEATURES[0])
        self.b.review(number, "fail")
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.bet()["status"], "building")
        self.b.push(number)
        self.b.review(number, "fail")
        gft.run(self.b)
        self.assertEqual(self.bet()["stop_reason"], f"step 1: review of #{number} failed 2 times")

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
COMMANDS = ("run", "approve_plan", "approve_bet_same", "approve_bet_changed", "withdraw")
# What the builder is given after each command (and three daily runs), for a bet whose step 1 (`ping`) has
# pull request #61, by what GitHub and the review gate then say about #61. `ping` is built again only when
# #61 was closed unmerged and the owner then approved the plan or the bet again.
BUILDING = {  # the bet is building while #61 is open
    "unreviewed": ([], [], [], [], []),
    "passed": ([], [], [], [], []),
    "failed_once": ([], [], [], [], []),
    "failed_twice": ([], [], [], [], []),
    "merged": (["pong"], ["pong"], ["pong"], ["pong"], []),
    "closed": ([], [], ["ping"], ["pong"], []),
}
STOPPED = {  # review failed #61 twice and a run stopped the bet; then this happened to #61
    "still_failed": ([], [], [], [], []),
    "unreviewed": ([], [], [], [], []),
    "passed": ([], [], [], [], []),
    "merged": ([], ["pong"], ["pong"], ["pong"], []),
    "closed": ([], ["ping"], ["ping"], ["pong"], []),
}
NOT_BUILT = ([], ["ping"], ["ping"], ["pong"], [])  # step 1 was not built, so it has no pull request


class Steps(Base):
    """A bet whose step 1 has a pull request, and what GitHub and the review gate can then say about it."""

    def building(self):
        self.approve()
        gft.run(self.b)
        self.next_day()
        return self.build_next(FEATURES[0])

    def stopped(self):
        number = self.building()
        self.b.review(number, "fail")
        self.b.push(number)
        self.b.review(number, "fail")
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.bet()["status"], "stopped")
        return number

    def github(self, number, what):
        if what == "unreviewed":
            self.b.push(number)
        elif what == "passed":
            self.b.push(number)
            self.b.review(number, "pass")
        elif what == "failed_once":
            self.b.review(number, "fail")
        elif what == "failed_twice":
            self.b.review(number, "fail")
            self.b.push(number)
            self.b.review(number, "fail")
        elif what == "merged":
            self.b.merge(number)
        elif what == "closed":
            self.b.close(number)


class StateTable(Steps):
    """Every step status crossed with what GitHub says and each command: what is built, what the brief says,
    and that a step already on main, or with its pull request open, is never attempted again."""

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
        elif name == "withdraw":
            gft.withdraw(self.b, BET_ID)
        for _ in range(3):
            self.next_day()
            gft.run(self.b)
        return self.b.built()[before:]

    def check_brief(self, number, what):
        """The brief says what the state says, after the same reconcile."""
        state = self.b.state()
        bet = state["bets"][BET_ID]
        items = {i["id"]: i for i in FakeBrief(self.b).gather()}
        item = items.get(f"bet-{BET_ID}")
        self.assertEqual(item is not None and item["kind"] == "bet_stopped", bet["status"] == "stopped", items)
        if item is not None and bet["status"] == "stopped":
            merged = sum(1 for f in bet["steps"] if state["requests"][f]["status"] == "merged")
            self.assertIn(f"; {merged} of {len(bet['steps'])} steps merged", item["reason"])
        held = items.get(f"pr-{number}", {}).get("kind") == "pr_held"
        self.assertEqual(held, what == "passed", items)  # "passed review" only for a pass on the current head

    def test_building(self):
        for what, expected in BUILDING.items():
            for name, built in zip(COMMANDS, expected):
                with self.subTest(github=what, command=name):
                    self.setUp()
                    number = self.building()
                    self.github(number, what)
                    self.assertEqual(self.command(name), built)
                    self.check_brief(number, what)
                    if what == "failed_twice" and name in ("run", "approve_plan"):
                        self.assertEqual(self.bet()["stop_reason"], f"step 1: review of #{number} failed 2 times")

    def test_stopped(self):
        for what, expected in STOPPED.items():
            for name, built in zip(COMMANDS, expected):
                with self.subTest(github=what, command=name):
                    self.setUp()
                    number = self.stopped()
                    self.github(number, what)
                    self.assertEqual(self.command(name), built)
                    self.check_brief(number, what)
                    if name in ("approve_plan", "approve_bet_same") and what != "closed":
                        self.assertEqual(self.bet()["status"], "building")  # earlier failures were seen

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

    def test_a_step_on_main_is_never_attempted_again(self):
        # Merged once, then every command, each followed by runs, in turn.
        number = self.building()
        self.b.merge(number)
        for name in COMMANDS[:-1] + ("approve_bet_same", "approve_bet_changed"):
            self.command(name)
            for pr in list(self.b.pulls):
                self.b.merge(pr["number"])
        self.assertEqual(self.b.built().count("ping"), 1)
        self.assertEqual(self.b.built().count("pong"), 1)


class Reconcile(Steps):
    def test_resuming_after_the_owner_merged_the_stopped_step_builds_the_next_one(self):
        number = self.stopped()
        self.b.merge(number)  # the owner fixed it and merged it
        self.assertEqual(gft.approve_plan(self.b, BET_ID)["event"], "plan_approved")
        self.next_day()
        self.assertEqual(self.build_next(FEATURES[1]), number + 1)

    def test_resuming_while_the_step_is_open_waits_for_it_then_builds_the_next_one(self):
        number = self.stopped()
        gft.approve_plan(self.b, BET_ID)
        self.next_day()
        built = self.b.built()
        self.assertEqual(gft.run(self.b)["event"], "idle")  # step 1 waits for its pull request
        self.assertEqual((self.b.built(), self.bet()["status"]), (built, "building"))
        self.b.merge(number)
        self.next_day()
        self.assertEqual(self.build_next(FEATURES[1]), number + 1)

    def test_the_brief_reads_github_not_the_local_record(self):
        number = self.stopped()
        self.b.merge(number)  # the local record still says the pull request is open
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "pr")
        item = next(i for i in FakeBrief(self.b).gather() if i["id"] == f"bet-{BET_ID}")
        self.assertIn("1 of 3 steps merged", item["reason"])
        self.assertEqual(self.b.state()["requests"][FEATURES[0]]["status"], "pr")  # the brief saved nothing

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
