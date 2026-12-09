"""Eligibility, held paths, budget, kill switch and merging, with GitHub and the reviewer faked."""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import gizmo_review as gr

T0 = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)
MODEL = gr.REVIEWER["model"]


def stream(verdict, model=MODEL, used=None):
    rows = [{"type": "system", "subtype": "init", "model": model},
            {"type": "result", "subtype": "success", "num_turns": 7, "modelUsage": {m: {} for m in (used or [model])},
             "structured_output": verdict, "usage": {"input_tokens": 10, "output_tokens": 20}}]
    return "\n".join(json.dumps(r) for r in rows)


PASS = {"verdict": "pass", "summary": "Tried to break it; nothing found.", "findings": []}
FAIL = {"verdict": "fail", "summary": "Retry loses a write.", "findings": [
    {"severity": "blocker", "file": "src/gizmo_core/runtime/core.py", "line": 12, "problem": "Lost write",
     "evidence": "test_retry fails: expected 2 records, got 1"}]}


def pr(number=7, author=gr.OWNER, fork=False, base="main", labels=(gr.LABEL,), files=("src/x.py",),
       merge="CLEAN", checks=("SUCCESS", "SUCCESS"), head="h1"):
    return {"number": number, "title": f"Change {number}", "body": "", "author": {"login": author},
            "isCrossRepository": fork, "baseRefName": base, "headRefName": f"b{number}", "headRefOid": head,
            "labels": [{"name": l} for l in labels], "files": [{"path": p} for p in files],
            "mergeStateStatus": merge,
            "statusCheckRollup": [{"name": n, "conclusion": c} for n, c in zip(gr.REQUIRED_CHECKS, checks)]}


class FakeGate(gr.Gate):
    def __init__(self, root):
        super().__init__(root=root, clock=lambda: T0)
        self.prs, self.diffs, self.calls, self.notes = [], {}, [], []
        self.reviewer_output = (0, stream(PASS))
        self.merge_error = None

    def pull_requests(self):
        return self.prs

    def diff(self, number):
        return self.diffs.get(number, f"diff for {number}")

    def set_status(self, sha, state, description):
        self.calls.append(("status", sha, state))

    def comment(self, number, body):
        self.calls.append(("comment", number, body))

    def update_branch(self, number):
        self.calls.append(("update", number))

    def merge(self, number, sha):
        if self.merge_error:
            raise subprocess.CalledProcessError(1, ["gh"], stderr=self.merge_error)
        self.calls.append(("merge", number, sha))

    def deploy(self):
        self.calls.append(("deploy",))

    def notify(self, message):
        self.notes.append(message)

    def prepare(self, pr, diff, workdir):
        workdir.mkdir(parents=True)
        self.calls.append(("prepare", pr["number"]))

    def cleanup(self, workdir):
        pass

    def run_reviewer(self, workdir):
        self.calls.append(("review",))
        return self.reviewer_output

    def log(self, event, **fields):
        self.folder.mkdir(parents=True, exist_ok=True)
        return {"event": event, **fields}

    def kinds(self):
        return [c[0] for c in self.calls]


class PromptTests(unittest.TestCase):
    def test_prompt_names_every_allowed_shell_form_and_requires_a_test_run(self):
        for allowed in gr.ALLOWED:
            if allowed.startswith("Bash("):
                self.assertIn(allowed[5:].split(":")[0], gr.PROMPT)
        self.assertIn("no pipes", gr.PROMPT)
        self.assertIn("Run at least one test command", gr.PROMPT)


class GateTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.g = FakeGate(Path(temp.name))

    def events(self):
        return [e["event"] for e in gr.run(self.g)]

    def test_only_owner_prs_from_this_repo_with_the_label_are_touched(self):
        self.g.prs = [pr(1, author="someone-else"), pr(2, fork=True), pr(3, labels=()), pr(4, base="release")]
        self.assertEqual(self.events(), [])
        self.assertEqual(self.g.calls, [])

    def test_passing_review_with_green_checks_merges_and_deploys(self):
        self.g.prs = [pr(7)]
        self.assertEqual(self.events(), ["reviewed", "merged"])
        self.assertEqual(self.g.kinds(), ["prepare", "review", "comment", "status", "merge", "deploy"])
        self.assertIn(("status", "h1", "success"), self.g.calls)
        self.assertIn("Auto-merged #7", self.g.notes[-1])

    def test_failing_review_never_merges_and_a_blocker_overrides_a_pass_verdict(self):
        self.g.prs = [pr(7)]
        self.g.reviewer_output = (0, stream({**FAIL, "verdict": "pass"}))
        self.assertEqual(self.events(), ["reviewed"])
        self.assertIn(("status", "h1", "failure"), self.g.calls)
        self.assertNotIn("merge", self.g.kinds())
        comment = next(c[2] for c in self.g.calls if c[0] == "comment")
        self.assertIn("**blocker**", comment)
        self.assertIn("test_retry fails", comment)

    def test_unpinned_model_or_no_verdict_is_an_error_not_a_pass(self):
        self.g.prs = [pr(7)]
        self.g.reviewer_output = (0, stream(PASS, used=[MODEL, "claude-other"]))
        self.assertEqual(self.events(), ["review_failed"])
        self.assertIn(("status", "h1", "error"), self.g.calls)
        self.g.calls.clear()
        self.g.reviewer_output = (0, stream(None))
        self.assertEqual(self.events(), ["review_failed"])
        self.g.reviewer_output = ("timeout", "")
        self.assertEqual(self.events(), ["review_failed"])
        self.assertNotIn("merge", self.g.kinds())

    def test_held_paths_are_reviewed_but_left_for_the_owner(self):
        self.g.prs = [pr(7, files=("src/x.py", ".github/workflows/test.yml", "ops/install.sh"))]
        self.assertEqual(self.events(), ["reviewed", "held_for_owner"])
        self.assertNotIn("merge", self.g.kinds())
        self.assertEqual(sum(1 for c in self.g.calls if c[0] == "comment"), 2)
        self.assertEqual(self.events(), ["held_for_owner"])  # noted once per head
        self.assertEqual(sum(1 for c in self.g.calls if c[0] == "comment"), 2)

    def test_behind_branch_is_updated_and_the_same_diff_is_not_reviewed_again(self):
        self.g.prs = [pr(7, merge="BEHIND")]
        self.assertEqual(self.events(), ["reviewed", "updated_branch"])
        self.g.prs = [pr(7, merge="CLEAN", head="h2")]
        self.assertEqual(self.events(), ["merged"])
        self.assertEqual(self.g.kinds().count("review"), 1)
        self.assertIn(("status", "h2", "success"), self.g.calls)
        self.assertIn(("merge", 7, "h2"), self.g.calls)

    def test_pending_or_failed_checks_wait(self):
        self.g.prs = [pr(7, merge="BLOCKED", checks=("SUCCESS", "PENDING"))]
        self.assertEqual(self.events(), ["reviewed", "waiting_checks"])
        self.g.prs = [pr(7, merge="CLEAN", checks=("SUCCESS", "FAILURE"))]
        self.assertEqual(self.events(), ["waiting_checks"])
        self.assertNotIn("merge", self.g.kinds())

    def test_a_new_diff_gets_a_new_review(self):
        self.g.prs = [pr(7, merge="BLOCKED")]
        self.events()
        self.g.diffs[7] = "a different diff"
        self.g.prs = [pr(7, head="h3", merge="BLOCKED")]
        self.events()
        self.assertEqual(self.g.kinds().count("review"), 2)

    def test_one_review_per_pass_and_a_daily_cap(self):
        self.g.prs = [pr(7, merge="BLOCKED"), pr(8, merge="BLOCKED")]
        self.assertEqual(self.events(), ["reviewed", "waiting_checks"])
        self.assertEqual(self.events(), ["waiting_checks", "reviewed", "waiting_checks"])
        ledger = self.g.folder / "ledger"
        for i in range(gr.DAILY_CAP):
            (ledger / f"extra-{i}").mkdir(parents=True)
            (ledger / f"extra-{i}" / "review.json").write_text(json.dumps({"started_at": T0.isoformat()}))
        self.g.prs = [pr(9)]
        self.assertEqual(self.events(), ["waiting_daily_cap"])
        self.assertEqual(len([n for n in self.g.notes if "Daily review limit" in n]), 1)

    def test_kill_switch_stops_everything(self):
        (self.g.root / gr.KILL_SWITCH.name).write_text("")
        self.g.prs = [pr(7)]
        self.assertEqual(self.events(), ["disabled"])
        self.assertEqual(self.g.calls, [])

    def test_merge_refusal_is_recorded_without_deploying(self):
        self.g.prs = [pr(7)]
        self.g.merge_error = "Head branch was modified"
        self.assertEqual(self.events(), ["reviewed", "merge_refused"])
        self.assertNotIn("deploy", self.g.kinds())

    def test_reviewer_session_has_no_github_credentials(self):
        import os
        os.environ["GH_TOKEN"] = "fictional-token"
        self.addCleanup(os.environ.pop, "GH_TOKEN")
        env = gr.Gate(root=self.g.root).session_env(self.g.root / "work-x")
        self.assertNotIn("GH_TOKEN", env)
        self.assertTrue(env["GH_CONFIG_DIR"].endswith("-noauth"))
        self.assertEqual(Path(env["GIT_CONFIG_GLOBAL"]).read_text(), "")


if __name__ == "__main__":
    unittest.main()
