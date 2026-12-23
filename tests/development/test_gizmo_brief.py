"""The owner's decision brief: which items, in what order, at most five, no record content, judge predictions
shown as recommendations, and default-proceed switched off. GitHub is faked; the local root is temporary."""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import gizmo_brief as gb
import gizmo_review as gr
import test_gizmo_review as tgr

T0 = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
SECRET = "Fictional private detail 7f3a"  # planted in every free-text field the tools record
SIG_A, SIG_B = "a" * 12, "b" * 12


def pr(number, labels=(), title=None, at="2026-12-20T10:00:00Z", files=("src/x.py",)):
    return {"number": number, "title": title or f"Add fictional thing {number}", "body": SECRET,
            "author": {"login": gr.OWNER}, "isCrossRepository": False, "baseRefName": "main",
            "labels": [{"name": n} for n in labels], "createdAt": at, "headRefOid": f"head-{number}",
            "headRefName": f"b{number}", "files": [{"path": f} for f in files]}


class Gate(tgr.FakeGate):
    """The review gate's own run loop and files, over the brief's faked pull requests."""

    def __init__(self, root, pulls):
        super().__init__(root)
        self.pulls = pulls

    def pull_requests(self):
        return self.pulls


class FakeBrief(gb.Brief):
    def __init__(self, root, pulls):
        super().__init__(root=root, clock=lambda: T0)
        self.pulls = pulls

    def pull_requests(self):
        return self.pulls

    def pr_state(self, number):
        return None


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(value, list):
        path.write_text("".join(json.dumps(v) + "\n" for v in value))
    else:
        path.write_text(json.dumps(value))


class BriefTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pulls = [pr(11, labels=[gr.LABEL, gr.HOLD_LABEL], at="2026-12-19T10:00:00Z"),
                      pr(12, at="2026-12-18T10:00:00Z"),
                      pr(13, labels=[gr.LABEL]),  # agent-ready and not held: the gate handles it
                      {**pr(14), "author": {"login": "someone-else"}},  # not the owner's
                      pr(15, labels=[gr.LABEL], at="2026-12-20T11:00:00Z", files=("ops/install.sh",))]
        self.gate = Gate(self.root, self.pulls)
        self.review()  # the real gate passes 11, 13 and 15; it holds 11 (label) and 15 (a held path)
        write(self.root / "fix" / "state.json", {"attempts": {
            SIG_A: [{"at": "2026-12-17T10:00:00Z", "run": "fx-1", "outcome": "correct_refusal"}],
            SIG_B: [{"at": "2026-12-16T10:00:00Z", "run": "fx-2", "outcome": "not_fixed"}],
            "c" * 12: [{"at": "2026-12-16T10:00:00Z", "run": "fx-3", "outcome": "pr", "pr": 13}]}})
        write(self.root / "fix" / "ledger" / "fx-1" / "run.json", {"outcome": {"summary": SECRET, "test": SECRET}})
        write(self.root / "problems" / "state.json", {"problems": {SIG_B: {"status": "open"}}})
        write(self.root / "feature" / "state.json", {"requests": {
            "f1": {"status": "merged"}, "f2": {"status": "not_built"}, "f3": {"status": "planned"}}, "bets": {
            "bet0000001": {"bet": "bet0000001", "status": "stopped", "stop_reason": "step 2: not built",
                           "steps": ["f1", "f2", "f3"], "approved_at": "2026-12-10T10:00:00Z",
                           "stopped_at": "2026-12-15T10:00:00Z", "source_id": "input-" + "9" * 64},
            "bet0000002": {"bet": "bet0000002", "status": "needs_approval", "steps": ["f4", "f5"],
                           "dropped": [{"step": 2, "reasons": ["privacy check: line 3 private-term"]}],
                           "approved_at": "2026-12-14T10:00:00Z"},
            "bet0000003": {"bet": "bet0000003", "status": "building", "steps": []},
            "bet0000004": {"bet": "bet0000004", "status": "done", "steps": []}}})
        write(self.root / "judge" / "predictions.jsonl", [
            {"question": "pr-11", "verdict": "decide", "answer": "merge", "run": "jd-1", "reasoning": SECRET,
             "citations": [SECRET]},
            {"question": f"problem-{SIG_A}-fx-1", "verdict": "hold", "answer": None, "run": "jd-2",
             "reasoning": SECRET}])

    def review(self, verdict=tgr.PASS):
        self.gate.reviewer_output = (0, tgr.stream(verdict))
        for _ in self.pulls:
            gr.run(self.gate)

    def push(self, number, diff=None):
        pull = next(p for p in self.pulls if p["number"] == number)
        pull["headRefOid"] += "+"
        if diff != "same":
            self.gate.diffs[number] = f"diff for {pull['headRefOid']}"

    def brief(self, pulls=None):
        return FakeBrief(self.root, self.pulls if pulls is None else pulls).brief()

    def test_lists_the_right_items_most_consequential_first_and_caps_at_five(self):
        report = self.brief()
        self.assertEqual([i["id"] for i in report["items"]],
                         ["bet-bet0000001", "bet-bet0000002", "pr-11", "pr-15", "pr-12"])
        self.assertEqual(report["more"], 2)  # the two handed-back problems
        self.assertEqual(report["counts"], {"bet_stopped": 1, "plan_waiting": 1, "pr_held": 2, "pr_unlabelled": 1,
                                            "problem_handed_back": 2})
        items = {i["id"]: i for i in report["items"]}
        self.assertEqual(items["bet-bet0000001"]["reason"], "stopped at step 2: not built; 1 of 3 steps merged")
        self.assertEqual(items["bet-bet0000002"]["reason"], "1 of 3 planned specifications were dropped: 1 failed the privacy check")
        self.assertEqual((items["pr-11"]["where"], items["pr-15"]["where"], items["pr-12"]["where"]),
                         ("phone", "computer", "phone"))
        self.assertEqual(items["pr-12"]["reason"], "no agent-ready label, so not reviewed")
        self.assertEqual(items["pr-11"]["title"], "Add fictional thing 11")

    def test_a_held_pr_whose_later_review_failed_is_not_listed_as_passed(self):
        self.push(11)
        self.review(tgr.FAIL)  # a new diff on 11, and the real gate fails it
        ids = [i["id"] for i in self.brief()["items"]]
        self.assertNotIn("pr-11", ids)  # not "passed review"; its branch is the fixer's or the owner's own
        self.assertIn("pr-15", ids)

    def test_a_held_pr_stays_held_after_its_branch_is_updated_with_the_same_diff(self):
        self.push(15, diff="same")
        self.review(tgr.FAIL)  # nothing new to review: the gate keeps its pass, on the new head (status_head)
        self.assertEqual(next(i for i in self.brief()["items"] if i["id"] == "pr-15")["kind"], "pr_held")

    def test_a_pr_held_only_by_a_risk_flag_is_listed_for_the_owner(self):
        self.push(13)
        self.review({**tgr.PASS, "risk": tgr.risk(exposes_network="binds to every interface")})
        item = next(i for i in self.brief()["items"] if i["id"] == "pr-13")
        self.assertEqual((item["kind"], item["reason"]), ("pr_held", "passed review; the reviewer raised a risk flag"))

    def test_a_new_head_the_gate_has_not_reviewed_waits_for_the_gate(self):
        self.push(15)
        self.assertNotIn("pr-15", [i["id"] for i in self.brief()["items"]])

    def test_a_failed_feature_pr_waits_for_the_owner(self):
        self.pulls[0]["headRefName"] = gb.gizmo_feature.BRANCH_PREFIX + "0123456789-x"
        self.push(11)
        self.review(tgr.FAIL)
        item = next(i for i in self.brief()["items"] if i["id"] == "pr-11")
        self.assertEqual((item["kind"], item["where"]), ("pr_failed", "phone"))
        self.assertIn("close #11, or leave it open", item["action"])

    def test_problems_appear_once_room_allows(self):
        report = self.brief(pulls=[])
        ids = [i["id"] for i in report["items"]]
        self.assertEqual(ids[2:], [f"problem-{SIG_B}-fx-2", f"problem-{SIG_A}-fx-1"])  # held PRs no longer open drop out
        problem = report["items"][-1]
        self.assertEqual((problem["where"], problem["reason"]), ("computer", "the fixer reported: correct refusal"))
        self.assertEqual(problem["recommendation"]["text"], "the decision judge holds this for you")

    def predict(self, **row):
        with open(self.root / "judge" / "predictions.jsonl", "a") as handle:
            handle.write(json.dumps({"verdict": "decide", "run": "jd-9", **row}) + "\n")

    def items(self, pulls=None):
        return {i["id"]: i for i in FakeBrief(self.root, self.pulls if pulls is None else pulls).gather()}

    def test_a_judge_prediction_is_the_recommendation_and_says_it_is_a_prediction(self):
        self.predict(question=f"problem-{SIG_B}-fx-2", answer="wontfix")
        item = self.items()[f"problem-{SIG_B}-fx-2"]
        self.assertEqual((item["recommendation"]["answer"], item["recommendation"]["source"]),
                         ("wontfix", "judge prediction"))
        markdown = gb.as_markdown(self.brief(pulls=[]))
        self.assertIn("Recommendation: wontfix (the decision judge's prediction, not a decision).", markdown)

    def test_a_pr_prediction_counts_only_for_the_head_and_kind_it_was_made_for(self):
        self.assertIsNone(self.items()["pr-11"]["recommendation"])  # the judge's row names no head: not shown
        self.predict(question="pr-11", answer="merge", head="head-11", kind="pr_held")
        self.assertEqual(self.items()["pr-11"]["recommendation"]["answer"], "merge")
        self.predict(question="pr-11", answer="merge", head="head-11", kind="pr_unlabelled")  # an earlier kind
        self.assertEqual(self.items()["pr-11"]["recommendation"]["answer"], "merge")  # the matching one still counts
        self.push(11, diff="same")
        self.review()
        self.assertIsNone(self.items()["pr-11"]["recommendation"])  # made on an earlier head

    def test_a_failed_feature_pr_never_carries_an_earlier_merge_prediction(self):
        self.predict(question="pr-11", answer="merge", head="head-11", kind="pr_held")
        self.pulls[0]["headRefName"] = gb.gizmo_feature.BRANCH_PREFIX + "0123456789-x"
        self.push(11)
        self.review(tgr.FAIL)
        item = self.items()["pr-11"]
        self.assertEqual((item["kind"], item["recommendation"]), ("pr_failed", None))
        self.assertNotIn("Recommendation: merge", gb.as_markdown(self.brief()))

    def test_carries_no_record_content(self):
        report = self.brief(pulls=[])
        report_all = self.brief()
        for text in (json.dumps(report), json.dumps(report_all), gb.as_markdown(report), gb.as_markdown(report_all)):
            self.assertNotIn(SECRET, text)
            self.assertNotIn("input-", text)  # not even the bet's source input

    def test_markdown_splits_phone_from_computer(self):
        markdown = gb.as_markdown(self.brief())
        phone, computer = markdown.index("## From your phone"), markdown.index("## At your computer")
        self.assertLess(phone, markdown.index("PR #11"))
        self.assertLess(computer, markdown.index("Bet `bet0000001`"))
        self.assertLess(computer, markdown.index("PR #15"))
        self.assertIn("2 more not shown.", markdown)
        self.assertIn("Nothing proceeds without your answer.", markdown)

    def test_nothing_waiting(self):
        empty = FakeBrief(self.root / "empty", []).brief()
        self.assertEqual((empty["items"], empty["more"]), ([], 0))
        self.assertIn("Nothing waits for you.", gb.as_markdown(empty))

    def test_default_proceed_is_off_and_only_eligible_kinds_can_be_named(self):
        self.assertFalse(gb.DEFAULT_PROCEED_ENABLED)
        write(self.root / "brief" / gb.SETTINGS_NAME, {"default_proceed": {
            "problem_handed_back": {"after_hours": 72}, "pr_held": {"after_hours": 72},
            "bet_stopped": {"after_hours": 1}}})
        setting = self.brief()["default_proceed"]
        self.assertFalse(setting["enabled"])
        self.assertEqual(setting["configured"], {"problem_handed_back": {"after_hours": 72,
                                                                         "answers": ["expected", "wontfix"]}})
        self.assertEqual({r["kind"] for r in setting["refused"]}, {"pr_held", "bet_stopped"})
        self.assertEqual(setting["eligible_kinds"], ["problem_handed_back"])

    def test_the_brief_writes_nothing(self):
        before = sorted(p for p in self.root.rglob("*"))
        self.brief()
        self.assertEqual(sorted(p for p in self.root.rglob("*")), before)


class GitHubFails(unittest.TestCase):
    """The real Brief, with only the `gh` subprocess replaced: the list call and the per-pull-request call each
    fail, alone and together, in each way a call can fail. The brief never raises, decides nothing on what it
    couldn't read, and gives the time of the last successful read."""
    LAST_READ = "2026-12-20T09:00:00+00:00"
    FAILURES = {"exit": subprocess.CalledProcessError(1, ["gh"]), "no_gh": FileNotFoundError("gh"),
                "malformed": None}

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        step = {"feature": "f1", "bet": "bet0000003", "step": 1, "status": "pr", "content_sha256": "0" * 64,
                "attempts": [{"at": "2026-12-19T09:00:00Z", "run": "ft-1", "outcome": "pr", "pr": 21}],
                "github_prs": {"21": {"pr": 21, "state": "OPEN", "head": "head-21", "verdict": "fail",
                                      "read_at": self.LAST_READ}}}
        write(self.root / "feature" / "state.json", {"requests": {"f1": step}, "bets": {"bet0000003": {
            "bet": "bet0000003", "status": "stopped", "steps": ["f1"], "approved_at": "2026-12-18T09:00:00Z",
            "stopped_at": self.LAST_READ, "stop_reason": "step 1: review of #21 failed",
            "stopped_step": {"step": 1, "feature": "f1", "pr": 21, "head": "head-21", "cause": "review_failed"}}}})

    def brief(self, failing, how="exit"):
        calls = []

        def gh(args, **kwargs):
            call = args[2]  # "list" or "view"
            calls.append(call)
            if call in failing:
                if how == "malformed":
                    return subprocess.CompletedProcess(args, 0, stdout="<html>sign in</html>", stderr="")
                raise self.FAILURES[how]
            out = [pr(30)] if call == "list" else {"state": "CLOSED"}
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(out), stderr="")

        with mock.patch("subprocess.run", side_effect=gh):
            report = gb.Brief(root=self.root, clock=lambda: T0).brief()
        self.assertIn("list", calls)
        return report, gb.as_markdown(report)

    def test_the_list_failing(self):
        for how in self.FAILURES:
            with self.subTest(how=how):
                report, markdown = self.brief({"list"}, how)
                self.assertFalse(report["pulls_read"])
                self.assertFalse([i for i in report["items"] if i["kind"].startswith("pr_")])
                self.assertIn("list of open pull requests could not be read now", markdown)
                self.assertEqual(report["unknown"], [])  # `gh pr view 21` still says it was closed
                bet = next(i for i in report["items"] if i["kind"] == "bet_stopped")
                self.assertIn("building step 1 again", bet["action"])

    def test_the_pull_request_call_failing(self):
        for how in self.FAILURES:
            with self.subTest(how=how):
                report, markdown = self.brief({"view"}, how)
                self.assertTrue(report["pulls_read"])
                self.assertEqual([i["subject"] for i in report["items"] if i["kind"] == "pr_unlabelled"], [30])
                self.assertEqual(report["unknown"], [{"pr": 21, "as_of": self.LAST_READ}])
                self.assertIn(f"GitHub could not be read for #21; what this brief says of it is as of "
                              f"{self.LAST_READ}", markdown)
                bet = next(i for i in report["items"] if i["kind"] == "bet_stopped")
                self.assertIn("#21 could not be read now", bet["reason"])
                self.assertNotIn("close #21", bet["action"])  # its stored fail was not read now

    def test_both_failing(self):
        for how in self.FAILURES:
            with self.subTest(how=how):
                report, markdown = self.brief({"list", "view"}, how)
                self.assertFalse(report["pulls_read"])
                self.assertEqual(report["unknown"], [{"pr": 21, "as_of": self.LAST_READ}])
                self.assertEqual([i["kind"] for i in report["items"]], ["bet_stopped"])
                self.assertIn("list of open pull requests could not be read now", markdown)
                self.assertIn(f"as of {self.LAST_READ}", markdown)
                json.dumps(report)  # --json works as well


if __name__ == "__main__":
    unittest.main()
