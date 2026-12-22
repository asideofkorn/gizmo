"""Bets in the feature lane: approval, the planner, building the plan's steps in order, stopping a bet, the
caps and the kill switch, with the workspace, GitHub, Git and the model sessions faked."""
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import gizmo_feature as gft
from test_gizmo_feature import FakeBuilder, T0, TEXT, SOURCE, saved, stream, outcome

BET = ("# Fictional bet\n\nAdd a `ping` tool, a `pong` tool and a `status` tool.\n\n"
       "## Success\n\nAn agent can call all three and a test proves it.\n")
BET_ID = hashlib.sha256(BET.encode()).hexdigest()[:10]
BET_SOURCE = "input-" + "b" * 64
SPECS = [{"title": f"Add the {name} tool", "specification": f"Add a `{name}` tool.\n\n1. A test calls it."}
         for name in ("ping", "pong", "status")]
FEATURES = [hashlib.sha256(gft.spec_text(s).encode()).hexdigest()[:10] for s in SPECS]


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
        self.states, self.review_fails = {}, {}
        self.next_pr = 60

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

    def failed_reviews(self, number):
        return self.review_fails.get(number, 0)

    def publish(self, ref, branch, title, body, labels):
        self.next_pr += 1
        self.calls.append(("publish", branch, title, body, tuple(labels)))
        self.pulls.append({"number": self.next_pr, "headRefName": branch})
        return self.next_pr, f"https://github.com/example/gizmo/pull/{self.next_pr}"

    def merge(self, number):
        self.pulls = [p for p in self.pulls if p["number"] != number]
        self.states[number] = "MERGED"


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
        self.b.review_fails[number] = 1
        self.next_day()
        gft.run(self.b)
        self.assertEqual(self.bet()["status"], "building")
        self.b.review_fails[number] = 2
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
