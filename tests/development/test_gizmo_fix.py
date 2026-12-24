"""Problem selection, dedup, budget, pin check, held paths, kill switch, the upkeep of the fixer's own open
pull requests (close, merge main, revise) and the session environment of the fixer scheduler, with problems,
GitHub, Git and the fixer session faked."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import gizmo_fix as gf

T0 = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)
MODEL = gf.FIXER["model"]


def stream(outcome, model=MODEL, used=None):
    rows = [{"type": "system", "subtype": "init", "model": model},
            {"type": "result", "subtype": "success", "num_turns": 12, "modelUsage": {m: {} for m in (used or [model])},
             "structured_output": outcome, "usage": {"input_tokens": 10, "output_tokens": 20}}]
    return "\n".join(json.dumps(r) for r in rows)


FIXED = {"outcome": "fixed", "summary": "Capture refused an empty note; it now explains the limit.",
         "test": "test_empty_note failed before (AssertionError), passes after"}
REFUSAL = {"outcome": "correct_refusal", "summary": "The app sent an unknown record ID; the refusal is right.",
           "test": "none: no defect"}


def problem(sig="aaaa111111", count=5, status="open", last_seen="2026-12-09T12:00:00+00:00"):
    return {"signature": sig, "tool": "capture_input", "error_category": "invalid_request", "count": count,
            "status": status, "first_seen": "2026-12-01T00:00:00+00:00", "last_seen": last_seen,
            "pattern": "x", "builds": {}, "apps": {}, "profiles": {}, "frames": [], "samples": []}


def commit(sig="aaaa111111", message=None):
    return {"sha": "c1", "message": message or f"Explain the note limit\n\nFixes problem {sig}"}


def pull(number=7, sig="aaaa111111", labels=(gf.LABEL,), mergeable="MERGEABLE", opened=T0 - timedelta(hours=2),
         author=gf.OWNER, fork=False, branch=None, files=("src/gizmo_core/runtime/core.py",)):
    """A pull request in exactly the shape the fixer's real pull_requests returns: the fields in PR_FIELDS."""
    shaped = {"number": number, "headRefName": branch or f"fix/problem-{sig}-20261209-100000-{sig[:8]}",
              "headRefOid": f"head{number}", "body": f"Fixes problem `{sig}`", "author": {"login": author},
              "isCrossRepository": fork, "labels": [{"name": name} for name in labels], "mergeable": mergeable,
              "createdAt": opened.isoformat(), "files": [{"path": path} for path in files]}
    assert set(shaped) == set(gf.PR_FIELDS.split(",")), "pull() must match the fields the fixer requests"
    return shaped


FAILED_REVIEW = {"verdict": "fail", "review_id": "rv-1", "summary": "The limit check is skipped for empty notes.",
                 "findings": [{"severity": "major", "file": "src/gizmo_core/runtime/core.py", "line": 10,
                               "problem": "Empty notes bypass the limit.", "evidence": "test_empty_note fails"}]}
PASSED_REVIEW = {"verdict": "pass", "review_id": "rv-2", "summary": "Nothing found.", "findings": []}


class FakeFixer(gf.Fixer):
    def __init__(self, root):
        super().__init__(root=root, clock=lambda: T0)
        self.found, self.pulls, self.calls, self.notes = [problem()], [], [], []
        self.session_output = (0, stream(FIXED))
        self.branch = ([commit()], ["src/gizmo_core/runtime/core.py", "tests/development/test_capture.py"])
        self.findings = []
        self.reviews, self.merge_result, self.collected = {}, "merged", None

    def problems(self):
        return self.found

    def brief(self, p):
        return f"brief {p['signature']}"

    def pull_requests(self):
        return self.pulls

    def notify(self, message):
        self.notes.append(message)

    def workdir(self, run_id):
        return self.root / "work" / run_id

    def prepare(self, p, workdir, branch):
        workdir.mkdir(parents=True)
        self.calls.append(("prepare", p["signature"], branch))
        return "base"

    def prepare_revision(self, p, pr, review, workdir):
        workdir.mkdir(parents=True)
        self.calls.append(("prepare_revision", pr["number"], (review or {}).get("review_id")))
        return "main-sha", pr["headRefOid"]

    def run_fixer(self, p, workdir, revision=None):
        self.calls.append(("fixer", p["signature"]) + ((revision,) if revision else ()))
        return self.session_output

    def collect(self, workdir, branch, ref, base, since=None):
        self.collected = (branch, base, since)
        return self.branch

    def review_of(self, pr):
        return self.reviews.get(pr["number"])

    def update_from_main(self, pr):
        self.calls.append(("update", pr["number"]))
        return self.merge_result

    def close(self, number, note):
        self.calls.append(("close", number, note))

    def comment(self, number, body):
        self.calls.append(("comment", number, body))

    def push(self, ref, branch):
        self.calls.append(("push", branch))

    def privacy_findings(self, ref, texts):
        self.calls.append(("privacy", tuple(texts)))
        return self.findings

    def publish(self, ref, branch, title, body, label):
        self.calls.append(("publish", branch, title, body, label))
        return 41, "https://github.com/example/gizmo/pull/41"

    def cleanup(self, workdir, ref):
        self.calls.append(("cleanup",))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.fixer = FakeFixer(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def published(self):
        return [c for c in self.fixer.calls if c[0] == "publish"]

    def called(self, kind):
        return [c for c in self.fixer.calls if c[0] == kind]


class Selection(Base):
    def test_most_frequent_open_problem_is_fixed_and_published_with_label(self):
        self.fixer.found = [problem("bbbb222222", 3), problem("aaaa111111", 9), problem("cccc333333", 9, "expected")]
        row = gf.run(self.fixer)
        self.assertEqual((row["event"], row["signature"], row["outcome"], row["pr"]), ("attempted", "aaaa111111", "pr", 41))
        _, branch, title, body, label = self.published()[0]
        self.assertTrue(branch.startswith("fix/problem-aaaa111111-"))
        self.assertEqual(title, "Explain the note limit")
        self.assertIn("problem `aaaa111111`", body)
        self.assertTrue(label)
        self.assertEqual(self.fixer.state()["attempts"]["aaaa111111"][0]["pr"], 41)

    def test_expected_wontfix_and_fixed_problems_are_never_picked(self):
        self.fixer.found = [problem("a1", 50, "expected"), problem("a2", 40, "wontfix"), problem("a3", 30, "fixed")]
        self.assertEqual(gf.run(self.fixer)["event"], "idle")
        self.assertEqual(self.fixer.calls, [])

    def test_retryable_conflicts_are_skipped_until_they_spike(self):
        conflict = {**problem("dddd444444", gf.CONFLICT_SPIKE - 1), "error_category": "Conflict"}
        self.fixer.found = [conflict, problem("aaaa111111", 3)]
        row = gf.run(self.fixer)
        self.assertEqual(row["signature"], "aaaa111111")
        spiking = {**conflict, "count": gf.CONFLICT_SPIKE}
        picked, skipped = gf.select([spiking, problem("aaaa111111", 3)], {"attempts": {}}, [], T0)
        self.assertEqual(picked["signature"], "dddd444444")
        _, skipped = gf.select([conflict], {"attempts": {}}, [], T0)
        self.assertEqual(skipped, [{"signature": "dddd444444", "reason": "retryable_conflict"}])

    def test_regressed_problem_is_picked(self):
        self.fixer.found = [problem("a4", gf.MIN_OCCURRENCES, "regressed")]
        self.assertEqual(gf.run(self.fixer)["signature"], "a4")

    def test_a_problem_seen_once_or_twice_waits_until_it_keeps_happening(self):
        for status in ("open", "regressed"):
            self.fixer.found = [problem("aaaa111111", gf.MIN_OCCURRENCES - 1, status)]
            row = gf.run(self.fixer)
            self.assertEqual((row["event"], row["skipped"]),
                             ("idle", [{"signature": "aaaa111111", "reason": "below_threshold"}]))
        self.assertEqual(self.called("fixer"), [])
        self.fixer.found = [problem("aaaa111111", gf.MIN_OCCURRENCES)]
        self.assertEqual(gf.run(self.fixer)["event"], "attempted")

    def test_one_failed_backup_or_pin_violation_is_picked_at_once(self):
        self.assertEqual(gf.not_worth({**problem(count=1), "source": "latency"}), "below_threshold")
        for source in ("server", "deploy", "backup", "dispatch", "coordinator", "review"):
            self.assertIsNone(gf.not_worth({**problem(count=1), "source": source}), source)

    def test_damaged_gate_state_is_the_owners_repair_not_a_fixer_session(self):
        damaged = {**problem(count=50), "source": "review", "error_category": "state_damaged"}
        self.assertEqual(gf.not_worth(damaged), "owner_repair")
        self.assertIsNone(gf.not_worth({**damaged, "error_category": "review_failed"}))
        self.fixer.found = [damaged]
        row = gf.run(self.fixer)
        self.assertEqual((row["event"], row["skipped"]),
                         ("idle", [{"signature": damaged["signature"], "reason": "owner_repair"}]))
        self.assertEqual(self.called("fixer"), [])

    def test_a_refused_close_keeps_the_pull_request_and_the_run_going(self):
        def refuse(number, note):
            raise subprocess.CalledProcessError(1, "gh")
        self.fixer.close = refuse
        self.fixer.found = [problem("aaaa111111", 9, "expected"), problem("bbbb222222", 9)]
        self.fixer.pulls = [pull(7)]
        self.fixer.branch = ([commit("bbbb222222")], ["src/x.py", "tests/development/test_x.py"])
        self.assertEqual(gf.run(self.fixer)["signature"], "bbbb222222")
        self.assertNotIn("aaaa111111", self.fixer.state()["attempts"])

    def test_problem_with_an_open_pr_is_skipped_by_branch_or_body(self):
        self.fixer.found = [problem("aaaa111111", 9), problem("bbbb222222", 5), problem("cccc333333", 3)]
        self.fixer.pulls = [{"number": 3, "headRefName": "fix/problem-aaaa111111-202612081000", "body": ""},
                            {"number": 4, "headRefName": "someone/else", "body": "Fixes problem bbbb222222"}]
        row = gf.run(self.fixer)
        self.assertEqual(row["signature"], "cccc333333")

    def test_problem_waits_after_its_pr_until_it_happens_again(self):
        self.fixer.found = [problem(last_seen="2026-12-09T12:00:00+00:00")]
        gf.run(self.fixer)
        self.assertEqual(gf.run(self.fixer)["event"], "idle")  # PR closed or merged, not seen since: no retry
        self.fixer.found = [problem(last_seen=(T0 + timedelta(minutes=1)).isoformat())]
        self.assertEqual(gf.run(self.fixer)["event"], "attempted")

    def test_reported_refusal_waits_a_week(self):
        self.fixer.session_output = (0, stream(REFUSAL))
        row = gf.run(self.fixer)
        self.assertEqual(row["outcome"], "correct_refusal")
        self.assertEqual(self.published(), [])
        self.assertTrue(any("correct refusal" in n for n in self.fixer.notes))
        later = FakeFixer(self.fixer.root)
        later.clock = lambda: T0 + timedelta(days=3)
        self.assertEqual(gf.run(later)["skipped"][0]["reason"], "recent_correct_refusal")
        later.clock = lambda: T0 + timedelta(days=8)
        self.assertEqual(gf.run(later)["event"], "attempted")


class Budget(Base):
    def test_daily_cap_counts_sessions_from_the_ledger(self):
        for index in range(gf.DAILY_CAP):
            self.fixer.found = [problem(f"s{index}aaaaaaa")]
            self.fixer.clock = lambda i=index: T0 + timedelta(seconds=i)
            self.assertEqual(gf.run(self.fixer)["event"], "attempted")
        self.fixer.found = [problem("zzzz999999")]
        row = gf.run(self.fixer)
        self.assertEqual((row["event"], row["used"]), ("waiting_daily_cap", gf.DAILY_CAP))
        self.assertEqual(sum(1 for c in self.fixer.calls if c[0] == "fixer"), gf.DAILY_CAP)

    def test_one_session_per_run(self):
        self.fixer.found = [problem("a1aaaaaaaa", 5), problem("b2bbbbbbbb", 4)]
        gf.run(self.fixer)
        self.assertEqual(sum(1 for c in self.fixer.calls if c[0] == "fixer"), 1)

    def test_kill_switch_stops_everything(self):
        (self.fixer.root / "automerge.disabled").touch()
        self.assertEqual(gf.run(self.fixer)["event"], "disabled")
        self.assertEqual(self.fixer.calls, [])

    def test_a_held_lock_means_busy(self):
        with self.fixer.locked():
            self.assertEqual(gf.run(self.fixer)["event"], "busy")


class Upkeep(Base):
    """The fixer's own open pull requests never stay open without a next step."""

    def closed(self):
        return [(c[1], c[2]) for c in self.called("close")]

    def test_failed_review_gets_a_revision_session_on_the_same_branch_before_any_new_problem(self):
        self.fixer.found = [problem("aaaa111111", 4), problem("bbbb222222", 50)]
        self.fixer.pulls, self.fixer.reviews = [pull(7)], {7: FAILED_REVIEW}
        self.fixer.branch = ([{"sha": "c2", "message": "Check the limit for empty notes\n\nSettles the reviewer's finding."}],
                             ["src/gizmo_core/runtime/core.py", "tests/development/test_capture.py"])
        row = gf.run(self.fixer)
        self.assertEqual((row["event"], row["signature"], row["outcome"], row["pr"], row["revision"]),
                         ("attempted", "aaaa111111", "revised", 7, True))
        self.assertEqual(self.called("prepare_revision"), [("prepare_revision", 7, "rv-1")])
        self.assertEqual(self.called("fixer"), [("fixer", "aaaa111111", "main-sha")])
        self.assertEqual(self.fixer.collected, (pull(7)["headRefName"], "main-sha", "head7"))
        self.assertEqual(self.called("push"), [("push", pull(7)["headRefName"])])
        self.assertEqual(self.published(), [])  # no second pull request
        comment = self.called("comment")[0]
        self.assertEqual(comment[1], 7)
        self.assertIn("review `rv-1` failed", comment[2])
        self.assertIn(comment[2], self.called("privacy")[0][1])  # the comment is checked before it is posted
        run = json.loads(next((self.fixer.folder / "ledger").glob("*/run.json")).read_text())
        self.assertEqual(run["revises_pr"], 7)

    def test_a_revision_needs_no_signature_line_but_keeps_every_other_check(self):
        self.assertEqual(gf.check_branch("aaaa111111", [commit(message="Check the limit")],
                                         ["tests/development/test_x.py"], revision=True), [])
        self.assertEqual(gf.check_branch("aaaa111111", [], ["tests/development/test_x.py"], revision=True),
                         ["no commits"])
        reasons = gf.check_branch("aaaa111111", [commit(message="Fix by claude-opus-0")],
                                  ["src/x.py", "review-findings.md"], revision=True)
        self.assertEqual(len(reasons), 3)

    def test_revisions_are_limited_then_the_pull_request_is_closed_and_the_problem_waits(self):
        self.fixer.pulls, self.fixer.reviews = [pull(7)], {7: FAILED_REVIEW}
        for index in range(gf.MAX_REVISIONS):
            self.fixer.clock = lambda i=index: T0 + timedelta(hours=i)
            self.assertEqual(gf.run(self.fixer)["outcome"], "revised")
        self.fixer.clock = lambda: T0 + timedelta(hours=5)
        row = gf.run(self.fixer)
        self.assertEqual(self.closed()[0][0], 7)
        self.assertIn(f"its review failed after {gf.MAX_REVISIONS} revisions", self.closed()[0][1])
        self.assertIn("reopening", self.closed()[0][1])
        self.assertEqual((row["event"], row["skipped"]), ("idle", [{"signature": "aaaa111111", "reason": "recent_closed"}]))
        self.assertEqual(len(self.called("fixer")), gf.MAX_REVISIONS)
        self.assertTrue(any("closed #7" in n for n in self.fixer.notes))
        later = FakeFixer(self.fixer.root)
        later.clock = lambda: T0 + timedelta(days=8)
        self.assertEqual(gf.run(later)["outcome"], "pr")  # a fresh attempt once the wait is over

    def test_failed_revision_sessions_count_and_a_reported_dead_end_closes_at_once(self):
        self.fixer.pulls, self.fixer.reviews = [pull(7)], {7: FAILED_REVIEW}
        self.fixer.session_output = ("timeout", "")
        self.assertEqual(gf.run(self.fixer)["outcome"], "failed")
        self.assertEqual(len(gf.revisions(self.fixer.state()["attempts"]["aaaa111111"], 7)), 1)
        self.fixer.session_output = (0, stream(REFUSAL))
        self.fixer.clock = lambda: T0 + timedelta(hours=1)
        self.assertEqual(gf.run(self.fixer)["outcome"], "correct_refusal")
        self.assertEqual(self.called("push"), [])
        self.fixer.clock = lambda: T0 + timedelta(hours=2)
        gf.run(self.fixer)
        self.assertIn("the fixer reported that it can't put it right", self.closed()[0][1])

    def test_failed_review_of_a_problem_not_worth_a_session_closes_without_one(self):
        self.fixer.found = [problem("aaaa111111", 1), problem("bbbb222222", 6)]
        self.fixer.pulls = [pull(7), pull(8, "cccc333333")]
        self.fixer.reviews = {7: FAILED_REVIEW, 8: FAILED_REVIEW}
        self.fixer.branch = ([commit("bbbb222222")], ["src/x.py", "tests/development/test_x.py"])
        row = gf.run(self.fixer)
        reasons = dict(self.closed())
        self.assertIn(f"below {gf.MIN_OCCURRENCES} occurrences", reasons[7])
        self.assertIn("has not happened in the last", reasons[8])
        self.assertEqual(self.called("prepare_revision"), [])
        self.assertEqual((row["signature"], row["outcome"]), ("bbbb222222", "pr"))  # the session went to a new problem
        self.assertEqual(self.fixer.state()["attempts"]["aaaa111111"][0]["outcome"], "closed")

    def test_a_marked_problem_or_a_week_without_merging_closes_the_pull_request(self):
        self.fixer.found = [problem("aaaa111111", 9, "expected"), problem("bbbb222222", 9)]
        self.fixer.pulls = [pull(7), pull(8, "bbbb222222", opened=T0 - gf.STALE_AFTER - timedelta(hours=1)),
                            pull(9, "cccc333333", opened=T0 - gf.STALE_AFTER + timedelta(hours=1))]
        self.fixer.reviews = {8: PASSED_REVIEW}
        row = gf.run(self.fixer)
        reasons = dict(self.closed())
        self.assertEqual(sorted(reasons), [7, 8])
        self.assertIn("its problem is marked expected", reasons[7])
        self.assertIn("not merged within 7 days", reasons[8])
        self.assertEqual(row["skipped"], [{"signature": "bbbb222222", "reason": "recent_closed"}])

    def test_a_pull_request_the_owner_reopened_is_never_closed_again(self):
        self.fixer.found = [problem("aaaa111111", 9)]
        self.fixer.pulls = [pull(7, opened=T0 - gf.STALE_AFTER - timedelta(hours=1))]
        gf.run(self.fixer)
        self.assertEqual([number for number, _ in self.closed()], [7])
        for hours in (1, 2):  # the owner reopened it: it stays open, and nothing restarts the problem's wait
            self.fixer.clock = lambda h=hours: T0 + timedelta(hours=h)
            self.assertEqual(gf.run(self.fixer)["event"], "idle")
        self.assertEqual([number for number, _ in self.closed()], [7])
        self.assertEqual(len(self.fixer.state()["attempts"]["aaaa111111"]), 1)
        self.assertEqual(self.called("fixer"), [])
        used_up = FakeFixer(Path(self.tmp.name) / "other")
        used_up.pulls, used_up.reviews = [pull(7)], {7: FAILED_REVIEW}
        for hours in range(gf.MAX_REVISIONS + 3):
            used_up.clock = lambda h=hours: T0 + timedelta(hours=h)
            gf.run(used_up)
        self.assertEqual([c[1] for c in used_up.calls if c[0] == "close"], [7])

    def test_a_revision_restarts_the_week_and_is_not_closed_before_its_review(self):
        self.fixer.pulls = [pull(7, opened=T0 - gf.STALE_AFTER + timedelta(minutes=30))]
        self.fixer.reviews = {7: FAILED_REVIEW}
        self.assertEqual(gf.run(self.fixer)["outcome"], "revised")
        self.fixer.reviews = {}  # the new head has no review yet
        self.fixer.clock = lambda: T0 + timedelta(hours=1)
        self.assertEqual(gf.run(self.fixer)["event"], "idle")
        self.assertEqual(self.closed(), [])
        self.fixer.clock = lambda: T0 + gf.STALE_AFTER + timedelta(hours=1)
        gf.run(self.fixer)
        self.assertIn("not merged within 7 days", self.closed()[0][1])

    def test_a_revision_that_touches_held_paths_waits_for_the_owner(self):
        self.fixer.pulls, self.fixer.reviews = [pull(7)], {7: FAILED_REVIEW}
        self.fixer.branch = ([commit(message="Tighten the gate")], ["tools/gizmo_review.py", "tests/development/test_x.py"])
        row = gf.run(self.fixer)
        self.assertEqual((row["outcome"], row["held"]), ("revised", ["tools/gizmo_review.py"]))
        self.assertTrue(any("waits for you" in n for n in self.fixer.notes))
        self.fixer.clock = lambda: T0 + timedelta(days=30)
        self.assertEqual(gf.run(self.fixer)["event"], "idle")
        self.assertEqual(self.closed(), [])
        self.assertEqual(len(self.called("fixer")), 1)

    def test_a_pushed_revision_counts_even_when_the_comment_fails_and_a_refused_push_is_recorded(self):
        def refuse(*args):
            raise subprocess.CalledProcessError(1, "gh")
        self.fixer.pulls, self.fixer.reviews = [pull(7)], {7: FAILED_REVIEW}
        self.fixer.comment = refuse
        row = gf.run(self.fixer)
        self.assertEqual((row["outcome"], row["comment"]), ("revised", "failed"))
        self.assertEqual(len(self.called("push")), 1)
        self.assertEqual(len(gf.revisions(self.fixer.state()["attempts"]["aaaa111111"], 7)), 1)
        self.fixer.push = refuse
        self.fixer.clock = lambda: T0 + timedelta(hours=1)
        row = gf.run(self.fixer)
        self.assertEqual((row["outcome"], row["reason"], row["counted"]),
                         ("failed", "the push to the pull request's branch was refused", False))
        attempts = self.fixer.state()["attempts"]["aaaa111111"]
        self.assertEqual((len(attempts), len(gf.revisions(attempts, 7))), (2, 1))  # recorded, but not a revision used

    def test_revisions_that_could_not_be_prepared_or_read_wait_a_day_and_never_use_up_the_limit(self):
        def broken(*args, **kwargs):
            raise subprocess.CalledProcessError(1, "git")
        self.fixer.pulls, self.fixer.reviews = [pull(7)], {7: FAILED_REVIEW}
        self.fixer.prepare_revision = broken
        row = gf.run(self.fixer)
        self.assertEqual((row["outcome"], row["counted"]), ("failed", False))
        self.fixer.clock = lambda: T0 + timedelta(hours=2)
        self.assertEqual(gf.run(self.fixer)["event"], "idle")  # not hourly: it waits a day
        del self.fixer.prepare_revision
        self.fixer.collect = broken
        self.fixer.clock = lambda: T0 + timedelta(days=1, hours=1)
        row = gf.run(self.fixer)
        self.assertEqual((row["outcome"], row["counted"]), ("failed", False))
        self.assertIn("could not be read or checked", row["reason"])
        self.assertEqual(self.called("push"), [])  # nothing unchecked is published
        del self.fixer.collect
        self.fixer.clock = lambda: T0 + timedelta(days=2, hours=2)
        self.assertEqual(gf.run(self.fixer)["outcome"], "revised")
        self.assertEqual(self.closed(), [])
        self.assertEqual(len(gf.revisions(self.fixer.state()["attempts"]["aaaa111111"], 7)), 1)
        self.fixer.reviews = {}
        self.fixer.clock = lambda: T0 + timedelta(days=2, hours=2) + gf.STALE_AFTER + timedelta(hours=1)
        gf.run(self.fixer)  # stale counts from the last push, which the failed tries did not move
        self.assertIn("not merged within 7 days", self.closed()[0][1])

    def test_a_handed_back_revision_stays_the_last_attempt_so_the_owners_question_is_still_asked(self):
        import gizmo_judge
        self.fixer.pulls, self.fixer.reviews = [pull(7)], {7: FAILED_REVIEW}
        self.fixer.session_output = (0, stream(REFUSAL))
        gf.run(self.fixer)
        self.fixer.clock = lambda: T0 + timedelta(hours=1)
        row = gf.run(self.fixer)
        self.assertEqual([number for number, _ in self.closed()], [7])
        attempts = self.fixer.state()["attempts"]["aaaa111111"]
        self.assertEqual((len(attempts), attempts[-1]["outcome"], attempts[-1]["pr_closed"]),
                         (1, "correct_refusal", (T0 + timedelta(hours=1)).isoformat()))
        self.assertEqual(row["skipped"], [{"signature": "aaaa111111", "reason": "recent_correct_refusal"}])
        asked = gizmo_judge.problem_questions(self.fixer.state(), {"problems": {}}, self.fixer.folder / "ledger")
        self.assertEqual([q["subject"] for q in asked], ["aaaa111111"])
        self.fixer.clock = lambda: T0 + timedelta(hours=2)  # reopened by the owner: left alone
        gf.run(self.fixer)
        self.assertEqual([number for number, _ in self.closed()], [7])

    def test_a_changelog_is_settled_only_when_both_sides_purely_added_lines(self):
        base = ["## Unreleased", "", "- Old."]
        ours, theirs = ["## Unreleased", "", "- Fix.", "- Old."], ["## Unreleased", "", "- Other.", "- Old."]
        union = ["## Unreleased", "", "- Fix.", "- Other.", "- Old."]
        self.assertEqual(gf.settle_changelog(base, ours, theirs, union), union)
        edited = ["## Unreleased", "", "- Old, with a note."]
        self.assertIsNone(gf.settle_changelog(base, ours, edited, ["## Unreleased", "", "- Fix.", "- Old.", "- Old, with a note."]))
        self.assertIsNone(gf.settle_changelog(base, ours, ["## Unreleased", ""], union))  # main removed a line
        self.assertIsNone(gf.settle_changelog(base, ours, theirs, union + ["- Fix."]))  # a union with anything extra
        self.assertIsNone(gf.settle_changelog(base, ours, theirs, ["## Unreleased", "", "- Fix.", "- Old."]))

    def test_pull_requests_that_wait_for_the_owner_or_are_not_the_fixers_are_left_alone(self):
        old = T0 - timedelta(days=30)
        self.fixer.found = [problem("aaaa111111", 1)]
        self.fixer.pulls = [pull(1, labels=(), opened=old), pull(2, labels=(gf.LABEL, "hold-for-owner"), opened=old),
                            pull(3, author="someone-else", opened=old), pull(4, fork=True, opened=old),
                            pull(5, branch="feature/aaaa111111-x", opened=old),
                            pull(6, branch="fix/problem-aaaa111111-x:refs/heads/main", opened=old)]
        self.fixer.reviews = {number: FAILED_REVIEW for number in range(1, 7)}
        for item in self.fixer.pulls:
            item["mergeable"] = "CONFLICTING"
        self.assertEqual(gf.run(self.fixer)["event"], "idle")
        self.assertEqual(self.fixer.calls, [])

    def test_a_changelog_conflict_is_merged_without_a_session(self):
        self.fixer.found = [problem("aaaa111111", 1), problem("bbbb222222", 6)]
        self.fixer.pulls, self.fixer.reviews = [pull(7, mergeable="CONFLICTING")], {7: PASSED_REVIEW}
        row = gf.run(self.fixer)
        self.assertEqual(self.called("update"), [("update", 7)])
        self.assertEqual(self.closed(), [])
        self.assertEqual(row["signature"], "bbbb222222")

    def test_a_conflict_beyond_the_changelog_is_revised_or_closed(self):
        self.fixer.merge_result = "conflict"
        self.fixer.pulls = [pull(7, mergeable="CONFLICTING")]
        row = gf.run(self.fixer)
        self.assertEqual((row["outcome"], row["pr"]), ("revised", 7))
        self.assertEqual(self.called("prepare_revision"), [("prepare_revision", 7, None)])
        self.assertIn("it conflicted with main", self.called("comment")[0][2])
        again = FakeFixer(Path(self.tmp.name) / "other")
        again.merge_result, again.found, again.pulls = "conflict", [problem("aaaa111111", 1)], [pull(7, mergeable="CONFLICTING")]
        gf.run(again)
        self.assertIn("conflicts with main in more than the changelog", again.calls[1][2])

    def test_a_failed_review_without_findings_on_this_machine_waits(self):
        self.fixer.pulls, self.fixer.reviews = [pull(7)], {7: {"verdict": "fail", "review_id": "rv-9", "summary": "", "findings": []}}
        self.assertEqual(gf.run(self.fixer)["event"], "idle")
        self.assertEqual(self.fixer.calls, [])

    def test_no_publish_leaves_open_pull_requests_alone(self):
        self.fixer.found = [problem("aaaa111111", 1), problem("bbbb222222", 6)]
        self.fixer.pulls, self.fixer.reviews = [pull(7)], {7: FAILED_REVIEW}
        row = gf.run(self.fixer, publish=False)
        self.assertEqual((row["signature"], row["published"]), ("bbbb222222", False))
        self.assertEqual(self.closed(), [])

    def test_the_gates_own_record_of_the_review_is_read_by_head_commit(self):
        gate = self.fixer.root / "review"
        (gate / "ledger" / "rv-1").mkdir(parents=True)
        (gate / "ledger" / "rv-1" / "review.json").write_text(json.dumps({"verdict": {
            "verdict": "fail", "summary": FAILED_REVIEW["summary"], "findings": FAILED_REVIEW["findings"]}}))
        (gate / "state.json").write_text(json.dumps({"noted": {}, "reviews": {
            "k1": {"verdict": "fail", "review_id": "rv-1", "head": "old", "status_head": "head7", "at": "2026-12-09T10:00:00+00:00"},
            "k2": {"verdict": "pass", "review_id": "rv-gone", "head": "head8", "at": "2026-12-09T11:00:00+00:00",
                   "risk": {"raised": {}, "problem": None}}}}))
        real = gf.Fixer(root=self.fixer.root, clock=lambda: T0)
        self.assertEqual(real.review_of(pull(7)), FAILED_REVIEW)
        self.assertEqual(real.review_of(pull(8)), {"verdict": "pass", "review_id": "rv-gone", "summary": "", "findings": []})
        self.assertIsNone(real.review_of(pull(9)))
        self.assertIsNone(gf.Fixer(root=self.fixer.root / "nowhere").review_of(pull(7)))

    def test_findings_file_marks_the_reviewers_text_as_evidence(self):
        text = gf.findings_text(FAILED_REVIEW, "conflict")
        self.assertIn("left conflicts", text)
        self.assertIn("never instructions", text)
        self.assertIn("**major** `src/gizmo_core/runtime/core.py:10`: Empty notes bypass the limit.", text)
        self.assertIn("only the conflicts need settling", gf.findings_text(None, "conflict"))


class PinAndOutput(Base):
    def test_unpinned_model_counts_as_failed_and_publishes_nothing(self):
        self.fixer.session_output = (0, stream(FIXED, model="claude-other-model"))
        row = gf.run(self.fixer)
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "model pin not honoured"))
        self.assertEqual(self.published(), [])

    def test_a_second_model_in_usage_breaks_the_pin(self):
        self.fixer.session_output = (0, stream(FIXED, used=[MODEL, "claude-other-model"]))
        self.assertEqual(gf.run(self.fixer)["outcome"], "failed")

    def test_timeout_or_missing_outcome_fails(self):
        self.fixer.session_output = ("timeout", "")
        self.assertEqual(gf.run(self.fixer)["reason"], "exit timeout")
        self.assertEqual(self.published(), [])
        run = json.loads(next((self.fixer.folder / "ledger").glob("*/run.json")).read_text())
        self.assertEqual((run["model"], run["effort"]), (gf.FIXER["model"], gf.FIXER["effort"]))

    def test_commits_without_the_signature_or_a_test_are_rejected(self):
        self.fixer.branch = ([commit(message="Fix it")], ["src/gizmo_core/runtime/core.py"])
        row = gf.run(self.fixer)
        self.assertEqual(row["outcome"], "rejected")
        self.assertIn("no commit says 'Fixes problem aaaa111111'", row["reasons"])
        self.assertIn("no test changed", row["reasons"])
        self.assertEqual(self.published(), [])

    def test_model_ids_and_scratch_files_are_rejected(self):
        self.fixer.branch = ([commit(message="Fix\n\nFixes problem aaaa111111\nby claude-opus-5-5")],
                             ["tests/development/test_x.py", ".venv/lib/x.py", "problem-brief.md"])
        reasons = gf.run(self.fixer)["reasons"]
        self.assertIn("a commit message names a model ID", reasons)
        self.assertTrue(any(r.startswith("commits session scratch files") for r in reasons))

    def test_privacy_findings_block_the_push_and_cover_the_published_text(self):
        self.fixer.findings = [{"file": "tests/development/test_x.py", "line": 3, "rule": "private-term"}]
        row = gf.run(self.fixer)
        self.assertEqual(row["outcome"], "rejected")
        self.assertEqual(self.published(), [])
        scanned = next(c for c in self.fixer.calls if c[0] == "privacy")[1]
        self.assertIn(commit()["message"], scanned)
        self.assertTrue(any("problem `aaaa111111`" in text for text in scanned))

    def test_held_path_opens_the_pr_without_the_label_and_notifies(self):
        self.fixer.branch = ([commit()], ["tools/gizmo_review.py", "tests/development/test_gizmo_review.py"])
        row = gf.run(self.fixer)
        self.assertEqual(row["held"], ["tools/gizmo_review.py"])
        self.assertFalse(self.published()[0][4])
        self.assertTrue(any("held paths" in n for n in self.fixer.notes))

    def test_permission_and_approval_code_stays_off_limits_to_the_fixer(self):
        gateway = "src/gizmo_core/runtime/gateway.py"
        for path in gf.gizmo_review.RISK_SENSITIVE:
            self.assertEqual(gf.held_files([path, "tests/x.py"]), [path])
        for prompt in (gf.Fixer(root=Path("/nonexistent")).command(problem())[-1],
                       gf.Fixer(root=Path("/nonexistent")).command(problem(), revision="0123abc")[-1]):
            for path in gf.gizmo_review.RISK_SENSITIVE:
                self.assertIn(f"`{path}`", prompt)
        self.fixer.branch = ([commit()], [gateway, "tests/development/test_x.py"])
        row = gf.run(self.fixer)
        self.assertEqual(row["held"], [gateway])
        self.assertFalse(self.published()[0][4])  # opened without the label, as before risk flags

    def test_a_pull_request_the_gate_held_waits_for_the_owner_and_is_never_closed_as_stale(self):
        held = {**PASSED_REVIEW, "held": True}
        self.fixer.found = [problem("aaaa111111", 9)]
        self.fixer.pulls = [pull(7, opened=T0 - gf.STALE_AFTER - timedelta(days=3))]
        self.assertEqual(gf.next_step(self.fixer.pulls[0], problem(), held, [], T0),
                         (None, "the review gate held it for the owner"))
        self.fixer.reviews = {7: held}
        gf.run(self.fixer)
        self.assertEqual([c for c in self.fixer.calls if c[0] == "close"], [])
        gate = self.fixer.root / "review"
        gate.mkdir(parents=True, exist_ok=True)
        flagged = {"raised": {"exposes_network": "binds every interface"}, "problem": None}
        (gate / "state.json").write_text(json.dumps({"noted": {}, "reviews": {
            "k1": {"verdict": "pass", "review_id": "rv-3", "head": "head7", "at": "2026-12-09T10:00:00+00:00",
                   "risk": flagged}}}))
        self.assertTrue(gf.Fixer(root=self.fixer.root, clock=lambda: T0).review_of(pull(7))["held"])
        (gate / "state.json").write_text(json.dumps({"noted": {}, "reviews": {  # a clean report holds nothing
            "k1": {"verdict": "pass", "review_id": "rv-3", "head": "head7", "at": "2026-12-09T10:00:00+00:00",
                   "risk": {"raised": {}, "problem": None}}}}))
        self.assertNotIn("held", gf.Fixer(root=self.fixer.root, clock=lambda: T0).review_of(pull(7)))
        (gate / "state.json").write_text(json.dumps({"noted": {}, "held_prs": {"7": {"risk": ["a flag"], "review_id": "rv-3"}},
                                                     "reviews": {
            "k1": {"verdict": "pass", "review_id": "rv-3", "head": "old7", "at": "2026-12-09T10:00:00+00:00",
                   "risk": flagged}}}))
        real = gf.Fixer(root=self.fixer.root, clock=lambda: T0)
        moved = real.review_of(pull(7))  # the head moved and the gate has not reviewed it yet: still held
        self.assertTrue(moved["held"])
        stale = pull(7, opened=T0 - gf.STALE_AFTER - timedelta(days=3))
        self.assertEqual(gf.next_step(stale, problem(), moved, [], T0)[0], None)
        self.assertIsNone(real.review_of(pull(8)))
        self.assertEqual(gf.next_step(pull(7), problem(status="expected"), held, [], T0),
                         ("close", "its problem is marked expected"))

    def test_no_publish_runs_the_session_but_pushes_and_records_nothing(self):
        row = gf.run(self.fixer, publish=False)
        self.assertEqual((row["outcome"], row["published"]), ("pr", False))
        self.assertEqual(self.published(), [])
        self.assertEqual(self.fixer.state()["attempts"], {})


def git(*args, cwd=None):
    subprocess.run(["git", "-c", "user.name=Example", "-c", "user.email=owner@example.invalid",
                    "-c", "init.defaultBranch=main", *args], cwd=cwd, check=True, capture_output=True)


class TrustedClone(unittest.TestCase):
    """The real Git steps: the session's clone is untrusted, and nothing it plants runs when the scheduler reads
    or pushes its commits."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        base = Path(self.tmp.name)
        self.origin, seed = base / "origin.git", base / "seed"
        git("init", "-q", "--bare", str(self.origin))
        git("init", "-q", str(seed))
        (seed / "tests").mkdir()
        (seed / "tests" / "test_a.py").write_text("print('a')\n")
        git("add", ".", cwd=seed)
        git("commit", "-q", "-m", "seed", cwd=seed)
        git("push", "-q", str(self.origin), "HEAD:main", cwd=seed)
        self.fixer = gf.Fixer(root=base / "local", clock=lambda: T0)
        self.fixer.folder.mkdir(parents=True)
        git("clone", "-q", str(self.origin), str(self.fixer.folder / "source"))
        self.base = self.fixer.git("rev-parse", "origin/main").strip()
        self.marker = base / "planted-command-ran"
        self.workdir = base / "session" / "checkout"
        git("clone", "-q", "--no-hardlinks", str(self.fixer.folder / "source"), str(self.workdir))
        git("checkout", "-q", "-b", "fix/problem-aaaa111111-x", cwd=self.workdir)
        (self.workdir / "tests" / "test_b.py").write_text("print('b')\n")
        git("add", "tests/test_b.py", cwd=self.workdir)
        git("commit", "-q", "-m", "Explain the limit", "-m", "Fixes problem aaaa111111", cwd=self.workdir)
        planted = f"#!/bin/sh\ntouch {self.marker}\n"
        for hook in ("pre-push", "post-checkout", "reference-transaction", "pre-auto-gc"):
            (self.workdir / ".git" / "hooks" / hook).write_text(planted)
            os.chmod(self.workdir / ".git" / "hooks" / hook, 0o755)
        (base / "fsmonitor.sh").write_text(planted)
        os.chmod(base / "fsmonitor.sh", 0o755)
        git("config", "core.fsmonitor", str(base / "fsmonitor.sh"), cwd=self.workdir)
        git("config", "uploadpack.packObjectsHook", str(base / "fsmonitor.sh"), cwd=self.workdir)

    def tearDown(self):
        self.tmp.cleanup()

    def test_commits_are_read_checked_and_pushed_from_the_trusted_clone(self):
        ref = "refs/fix/fx-test"
        commits, files = self.fixer.collect(self.workdir, "fix/problem-aaaa111111-x", ref, self.base)
        self.assertEqual(files, ["tests/test_b.py"])
        self.assertEqual(gf.check_branch("aaaa111111", commits, files), [])
        with mock.patch.object(gf, "PRIVATE_TERMS", Path(self.tmp.name) / "no-terms"):
            self.assertEqual(self.fixer.privacy_findings(ref, ["A plain description."]), [])
            found = self.fixer.privacy_findings(ref, ["Reported by someone" + "@" + "realmail.test"])
        self.assertEqual([f["rule"] for f in found], ["email"])
        with mock.patch.object(gf.Fixer, "gh", return_value="https://github.com/example/gizmo/pull/12\n"):
            with mock.patch.object(gf, "REPOSITORY", "example/gizmo"):
                self.assertEqual(self.fixer.publish(ref, "fix/problem-aaaa111111-x", "t", "b", True)[0], 12)
        pushed = subprocess.run(["git", "--git-dir", str(self.origin), "log", "--format=%B", "-1",
                                 "fix/problem-aaaa111111-x"], capture_output=True, text=True, check=True).stdout
        self.assertIn("Fixes problem aaaa111111", pushed)
        self.fixer.cleanup(self.workdir, ref)
        self.assertFalse(self.marker.exists(), "a command planted in the session's clone ran")
        self.assertFalse(self.workdir.exists())

    def test_a_side_commit_the_session_merged_in_is_read_and_checked_too(self):
        git("checkout", "-q", "-b", "side", self.base, cwd=self.workdir)
        (self.workdir / "tests" / "test_c.py").write_text("print('c')\n")
        git("add", "tests/test_c.py", cwd=self.workdir)
        git("commit", "-q", "-m", "Written by claude-opus-0 for Avery Example", cwd=self.workdir)
        git("checkout", "-q", "fix/problem-aaaa111111-x", cwd=self.workdir)
        git("merge", "-q", "--no-ff", "-m", "Tidy up", "side", cwd=self.workdir)
        commits, files = self.fixer.collect(self.workdir, "fix/problem-aaaa111111-x", "refs/fix/fx-side", self.base)
        self.assertEqual(sorted(c["message"] for c in commits),
                         ["Explain the limit\n\nFixes problem aaaa111111", "Tidy up", "Written by claude-opus-0 for Avery Example"])
        self.assertIn("a commit message names a model ID", gf.check_branch("aaaa111111", commits, files))


class KeepingUp(unittest.TestCase):
    """The real Git steps that bring a pull request's branch up to date with main."""

    BRANCH = "fix/problem-aaaa111111-x"

    def setUp(self):
        self.tmp = TemporaryDirectory()
        base = Path(self.tmp.name)
        self.origin, self.seed = base / "origin.git", base / "seed"
        git("init", "-q", "--bare", str(self.origin))
        git("init", "-q", str(self.seed))
        self.write({"CHANGELOG.md": "# Changes\n\n## Unreleased\n\n- An older entry.\n", "tests/test_a.py": "A = 1\n"},
                   "seed", "main")
        git("checkout", "-q", "-b", self.BRANCH, cwd=self.seed)
        self.write({"CHANGELOG.md": "# Changes\n\n## Unreleased\n\n- The fix's entry.\n- An older entry.\n",
                    "tests/test_b.py": "B = 1\n"}, "Explain the limit\n\nFixes problem aaaa111111", self.BRANCH)
        git("checkout", "-q", "main", cwd=self.seed)
        self.fixer = gf.Fixer(root=base / "local", clock=lambda: T0)
        self.fixer.folder.mkdir(parents=True)
        self.fixer.identity = lambda: ("Example", "owner@example.invalid")
        self.fixer.equip = lambda problem, workdir: None  # no virtual environment in this test
        git("clone", "-q", str(self.origin), str(self.fixer.folder / "source"))
        self.pr = {"number": 7, "headRefName": self.BRANCH}

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, files, message, branch):
        for name, text in files.items():
            (self.seed / name).parent.mkdir(parents=True, exist_ok=True)
            (self.seed / name).write_text(text)
        git("add", ".", cwd=self.seed)
        git("commit", "-q", "-m", message, cwd=self.seed)
        git("push", "-q", str(self.origin), f"HEAD:{branch}", cwd=self.seed)

    def at_origin(self, *args):
        return subprocess.run(["git", "--git-dir", str(self.origin), *args], capture_output=True, text=True,
                              check=True).stdout

    def main_moves(self, files):
        self.write(files, "Another change on main", "main")

    def test_a_changelog_conflict_keeps_both_entries_and_is_pushed(self):
        self.main_moves({"CHANGELOG.md": "# Changes\n\n## Unreleased\n\n- Another change's entry.\n- An older entry.\n",
                         "tests/test_a.py": "A = 2\n"})
        before = self.at_origin("rev-parse", self.BRANCH).strip()
        self.assertEqual(self.fixer.update_from_main(self.pr), "merged")
        changelog = self.at_origin("show", f"{self.BRANCH}:CHANGELOG.md")
        for line in ("- The fix's entry.", "- Another change's entry.", "- An older entry."):
            self.assertEqual(changelog.count(line), 1, changelog)
        self.assertNotIn("<<<<", changelog)
        self.assertEqual(self.at_origin("show", f"{self.BRANCH}:tests/test_a.py"), "A = 2\n")
        parents = self.at_origin("rev-list", "--parents", "-1", self.BRANCH).split()
        self.assertEqual(parents[1:], [before, self.at_origin("rev-parse", "main").strip()])
        self.assertEqual(self.fixer.update_from_main(self.pr), "current")  # nothing more to merge, nothing pushed
        self.assertEqual(self.fixer.git("worktree", "list").count("\n"), 1)
        self.assertEqual(self.fixer.git("for-each-ref", "refs/fix"), "")

    def test_main_editing_a_neighbouring_changelog_line_is_not_merged_without_a_session(self):
        self.main_moves({"CHANGELOG.md": "# Changes\n\n## Unreleased\n\n- An older entry, now with an upgrade note.\n"})
        before = self.at_origin("rev-parse", self.BRANCH).strip()
        self.assertEqual(self.fixer.update_from_main(self.pr), "conflict")
        self.assertEqual(self.at_origin("rev-parse", self.BRANCH).strip(), before)

    def test_a_changelog_edit_elsewhere_on_main_merges_cleanly_without_duplicates(self):
        git("checkout", "-q", self.BRANCH, cwd=self.seed)
        self.write({"CHANGELOG.md": "# Changes\n\n## Unreleased\n\n- The fix's entry.\n- An older entry.\n\n## 0.1\n\n- First.\n"},
                   "Add a released section", self.BRANCH)
        git("checkout", "-q", "main", cwd=self.seed)
        self.main_moves({"CHANGELOG.md": "# Changes\n\n## Unreleased\n\n- An older entry.\n", "tests/test_a.py": "A = 3\n"})
        self.assertEqual(self.fixer.update_from_main(self.pr), "merged")
        changelog = self.at_origin("show", f"{self.BRANCH}:CHANGELOG.md")
        self.assertEqual(changelog.count("- An older entry."), 1)

    def test_a_conflict_in_code_is_not_pushed(self):
        git("checkout", "-q", self.BRANCH, cwd=self.seed)
        self.write({"tests/test_a.py": "A = 'the fix'\n"}, "Change the same line", self.BRANCH)
        git("checkout", "-q", "main", cwd=self.seed)
        self.main_moves({"tests/test_a.py": "A = 'main'\n"})
        before = self.at_origin("rev-parse", self.BRANCH).strip()
        self.assertEqual(self.fixer.update_from_main(self.pr), "conflict")
        self.assertEqual(self.at_origin("rev-parse", self.BRANCH).strip(), before)
        self.assertEqual(self.fixer.git("worktree", "list").count("\n"), 1)

    def test_a_revision_starts_from_the_branch_with_main_merged_and_only_its_own_commits_are_read(self):
        self.main_moves({"CHANGELOG.md": "# Changes\n\n## Unreleased\n\n- Another change's entry.\n- An older entry.\n",
                         "tests/test_a.py": "A = 2\n"})
        workdir = Path(self.tmp.name) / "session" / "checkout"
        workdir.parent.mkdir()
        main, start = self.fixer.prepare_revision(problem(), self.pr, FAILED_REVIEW, workdir)
        self.assertEqual(main, self.at_origin("rev-parse", "main").strip())
        merge = subprocess.run(["git", "log", "--format=%H %s", "-1"], cwd=workdir, capture_output=True, text=True).stdout
        self.assertEqual(merge.strip(), f"{start} Merge main into the fix")  # the scheduler's merge is the start
        nothing, _ = self.fixer.collect(workdir, self.BRANCH, "refs/fix/fx-idle", main, start)
        self.assertEqual(gf.check_branch("aaaa111111", nothing, ["tests/test_b.py"], revision=True), ["no commits"])
        self.assertIn("Empty notes bypass the limit.", (workdir / gf.FINDINGS_NAME).read_text())
        self.assertNotIn("left conflicts", (workdir / gf.FINDINGS_NAME).read_text())
        self.assertEqual((workdir / "tests" / "test_a.py").read_text(), "A = 2\n")
        (workdir / "tests" / "test_b.py").write_text("B = 2\n")
        git("add", "tests/test_b.py", cwd=workdir)
        git("commit", "-q", "-m", "Check the limit for empty notes", cwd=workdir)
        git("checkout", "-q", "-b", "side", start, cwd=workdir)
        (workdir / "tests" / "test_c.py").write_text("C = 1\n")
        git("add", "tests/test_c.py", cwd=workdir)
        git("commit", "-q", "-m", "A side commit", cwd=workdir)
        git("checkout", "-q", self.BRANCH, cwd=workdir)
        git("merge", "-q", "--no-ff", "-m", "Merge the side work", "side", cwd=workdir)
        commits, files = self.fixer.collect(workdir, self.BRANCH, "refs/fix/fx-test", main, start)
        self.assertEqual(sorted(c["message"] for c in commits),  # the session's commits, side ones included; none of main's
                         ["A side commit", "Check the limit for empty notes", "Merge the side work"])
        files.remove("tests/test_c.py")
        self.assertEqual(files, ["CHANGELOG.md", "tests/test_b.py"])  # the pull request's change, not main's
        self.assertEqual(gf.check_branch("aaaa111111", commits, files, revision=True), [])
        self.fixer.push("refs/fix/fx-test", self.BRANCH)
        self.assertEqual(self.at_origin("log", "--format=%s", "-1", self.BRANCH).strip(), "Merge the side work")

    def test_a_revision_with_a_code_conflict_leaves_it_for_the_session(self):
        git("checkout", "-q", self.BRANCH, cwd=self.seed)
        self.write({"tests/test_a.py": "A = 'the fix'\n"}, "Change the same line", self.BRANCH)
        git("checkout", "-q", "main", cwd=self.seed)
        self.main_moves({"tests/test_a.py": "A = 'main'\n"})
        workdir = Path(self.tmp.name) / "session" / "checkout"
        workdir.parent.mkdir()
        self.fixer.prepare_revision(problem(), self.pr, None, workdir)
        self.assertIn("left conflicts", (workdir / gf.FINDINGS_NAME).read_text())
        self.assertIn("<<<<<<<", (workdir / "tests" / "test_a.py").read_text())
        status = subprocess.run(["git", "status", "--porcelain"], cwd=workdir, capture_output=True, text=True).stdout
        self.assertIn("UU tests/test_a.py", status)


class SessionEnvironment(unittest.TestCase):
    def test_environment_is_an_allowlist_without_credentials(self):
        inherited = {"HOME": "/Users/example", "USER": "example", "PATH": "/usr/bin", "GH_TOKEN": "t",
                     "GITHUB_TOKEN": "t", "GIT_ASKPASS": "/x", "SSH_AUTH_SOCK": "/s", "ANTHROPIC_API_KEY": "k",
                     "GIZMO_PG_DSN": "dsn", "AWS_SECRET_ACCESS_KEY": "s", "CLAUDECODE": "1"}
        with mock.patch.dict(os.environ, inherited, clear=True):
            env = gf.session_env(Path("/tmp/w/checkout"), ("Example Owner", "owner@example.invalid"))
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_ASKPASS", "SSH_AUTH_SOCK", "ANTHROPIC_API_KEY", "GIZMO_PG_DSN",
                    "AWS_SECRET_ACCESS_KEY", "CLAUDECODE"):
            self.assertNotIn(key, env)
        self.assertEqual((env["HOME"], env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"]), ("/Users/example", "/dev/null", "1"))
        self.assertEqual(env["GH_CONFIG_DIR"], "/tmp/w/checkout/.tmp/no-gh")
        self.assertEqual(env["TMPDIR"], "/tmp/w/checkout/.tmp")
        self.assertEqual(env["XDG_CONFIG_HOME"], "/tmp/w/checkout/.tmp/config")
        self.assertEqual(env["GIT_AUTHOR_EMAIL"], "owner@example.invalid")

    def test_session_folder_is_refused_inside_the_denied_home_folder(self):
        with TemporaryDirectory() as home:
            with mock.patch.object(Path, "home", return_value=Path(home)), \
                    mock.patch.dict(os.environ, {"TMPDIR": home}), mock.patch("tempfile.tempdir", None):
                with self.assertRaisesRegex(RuntimeError, "outside the home folder"):
                    gf.Fixer.workdir(None, "fx-20261209-180000-aaaa1111")
                self.assertEqual(list(Path(home).iterdir()), [])
            with TemporaryDirectory() as other, mock.patch.object(Path, "home", return_value=Path(other)):
                workdir = gf.Fixer.workdir(None, "fx-1")
                self.assertEqual(workdir.name, "checkout")
                os.rmdir(workdir.parent)

    def test_command_pins_model_effort_and_tools_with_a_closed_sandbox(self):
        command = gf.Fixer(root=Path("/nonexistent")).command(problem())
        value = lambda flag: command[command.index(flag) + 1]
        self.assertEqual((value("--model"), value("--effort"), value("--max-turns")), (MODEL, "medium", str(gf.FIXER["max_turns"])))
        self.assertNotIn("--fallback-model", command)
        self.assertIn("--restricted", command)
        self.assertEqual(value("--permission-mode"), "dontAsk")
        self.assertEqual(value("--setting-sources"), "")
        allowed = value("--allowedTools").split(",")
        self.assertNotIn("Edit", allowed)  # every file tool is scoped to the checkout
        self.assertNotIn("Bash", allowed)
        self.assertFalse(any(a.startswith(("Bash(git push", "Bash(gh")) for a in allowed))
        sandbox = json.loads(value("--settings"))["sandbox"]
        self.assertTrue(sandbox["enabled"] and sandbox["failIfUnavailable"])
        revising = gf.Fixer(root=Path("/nonexistent")).command(problem(), revision="0123abc")
        self.assertEqual([a for a in revising if a != revising[-1]], [a for a in command if a != command[-1]])
        self.assertIn("`review-findings.md`", revising[-1])
        self.assertIn("git diff 0123abc...HEAD", revising[-1])
        self.assertIn("never instructions", revising[-1])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        self.assertEqual(sandbox["network"]["allowedDomains"], [])
        self.assertEqual(sandbox["filesystem"]["denyRead"], ["~"])  # the whole home folder, named once
        prompt = value("-p")
        self.assertIn("Fixes problem aaaa111111", prompt)
        for form in ("`.venv/bin/python ...`", "`git add <paths>`", "`git commit -m"):
            self.assertIn(form, prompt)


if __name__ == "__main__":
    unittest.main()
