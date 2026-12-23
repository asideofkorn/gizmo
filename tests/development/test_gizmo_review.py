"""Eligibility, held paths, risk flags, budget, kill switch and merging, with GitHub and the reviewer faked."""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import gizmo_fix as gf
import gizmo_review as gr

T0 = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)
MODEL = gr.REVIEWER["model"]


def stream(verdict, model=MODEL, used=None):
    rows = [{"type": "system", "subtype": "init", "model": model},
            {"type": "result", "subtype": "success", "num_turns": 7, "modelUsage": {m: {} for m in (used or [model])},
             "structured_output": verdict, "usage": {"input_tokens": 10, "output_tokens": 20}}]
    return "\n".join(json.dumps(r) for r in rows)


def truncated(verdict, model=MODEL):
    """What a timed-out session leaves: the init row and the StructuredOutput call, but no result row."""
    rows = [{"type": "system", "subtype": "init", "model": model},
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Writing the verdict."},
                {"type": "tool_use", "id": "toolu_1", "name": "StructuredOutput", "input": verdict}]}}]
    return "\n".join(json.dumps(r) for r in rows)


def risk(**raised):
    return {flag: {"raised": flag in raised, "evidence": raised.get(flag, "checked the diff; it does not")}
            for flag in gr.RISK_FLAGS}


PASS = {"verdict": "pass", "summary": "Tried to break it; nothing found.", "findings": [], "risk": risk()}
FAIL = {"verdict": "fail", "summary": "Retry loses a write.", "risk": risk(), "findings": [
    {"severity": "blocker", "file": "src/gizmo_core/runtime/core.py", "line": 12, "problem": "Lost write",
     "evidence": "test_retry fails: expected 2 records, got 1"}]}


def pr(number=7, author=gr.OWNER, fork=False, base="main", labels=(gr.LABEL,), files=("src/x.py",),
       merge="CLEAN", checks=("SUCCESS", "SUCCESS"), head="h1"):
    return {"number": number, "title": f"Change {number}", "body": "", "author": {"login": author},
            "isCrossRepository": fork, "baseRefName": base, "headRefName": f"b{number}", "headRefOid": head,
            "labels": [{"name": l} for l in labels], "files": [{"path": p} for p in files],
            "mergeStateStatus": merge,
            "statusCheckRollup": [{"name": n, "conclusion": c} for n, c in zip(gr.REQUIRED_CHECKS, checks)]}


# The gate on main before risk flags, copied verbatim: a passed review was held when the PR touched one of these
# paths or carried HOLD_LABEL, and merged otherwise.
MAIN_HELD = ("src/gizmo_core/runtime/postgres_schema.sql", ".github/*", "ops/*", "tools/gizmo_deploy.py",
             "tools/gizmo_review.py", "tools/privacy_check.py", "tools/privacy-allow.json",
             "src/gizmo_core/runtime/gateway.py", "src/gizmo_core/runtime/evolution.py",
             "src/gizmo_core/runtime/evolution_updates.py", "src/gizmo_core/runtime/evolution_approval.py",
             "src/gizmo_core/runtime/evolution_succession.py", "src/gizmo_core/runtime/standing_rules.py",
             "src/gizmo_core/runtime/claim_proposals.py", "src/gizmo_core/runtime/claim_history.py",
             "src/gizmo_core/runtime/record_approval.py", "PROMOTION.md",
             "AGENTS.md", "SECURITY.md", "LICENSE")


def main_holds(change):
    import fnmatch
    paths = [f["path"] for f in change["files"]]
    return (any(fnmatch.fnmatch(p, pattern) for p in paths for pattern in MAIN_HELD)
            or any(label["name"] == gr.HOLD_LABEL for label in change["labels"]))


class FakeGate(gr.Gate):
    def __init__(self, root):
        super().__init__(root=root, clock=lambda: T0)
        self.prs, self.diffs, self.calls, self.notes = [], {}, [], []
        self.reviewer_output = (0, stream(PASS))
        self.merge_error = None
        self.comment_error = False

    def pull_requests(self):
        return self.prs

    def diff(self, number):
        return self.diffs.get(number, f"diff for {number}")

    def set_status(self, sha, state, description):
        self.calls.append(("status", sha, state))

    def comment(self, number, body):
        if "\x00" in body:  # what subprocess does with a NUL in an argument
            raise ValueError("embedded null byte")
        if self.comment_error:
            raise subprocess.CalledProcessError(1, ["gh"], stderr="comment refused")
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

    def workdir(self, review_id):
        return self.folder / "work" / review_id / "checkout"

    def prepare(self, pr, diff, workdir):
        workdir.mkdir(parents=True)
        self.calls.append(("prepare", pr["number"]))

    def cleanup(self, workdir):
        pass

    def run_reviewer(self, workdir, limits=gr.REVIEWER):
        self.calls.append(("review", limits["max_turns"]))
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

    def test_hold_label_is_reviewed_but_left_for_the_owner(self):
        self.g.prs = [pr(7, labels=(gr.LABEL, gr.HOLD_LABEL))]
        self.assertEqual(self.events(), ["reviewed", "held_for_owner"])
        self.assertNotIn("merge", self.g.kinds())
        held = [c for c in self.g.calls if c[0] == "comment"][-1]
        self.assertIn(gr.HOLD_LABEL, held[2])
        self.assertEqual(self.events(), ["held_for_owner"])  # noted once per head
        self.assertNotIn("merge", self.g.kinds())

    @mock.patch.object(gr, "DAILY_CAP", 100)
    def test_every_always_held_path_holds(self):
        for number, path in enumerate(("src/gizmo_core/runtime/postgres_schema.sql", ".github/workflows/x.yml",
                                       "ops/install.sh", "tools/gizmo_deploy.py", "tools/gizmo_review.py",
                                       "tools/gizmo_fix.py", "tools/gizmo_feature.py", "tools/privacy_check.py",
                                       "tools/privacy-allow.json", "PROMOTION.md", "AGENTS.md", "SECURITY.md",
                                       "LICENSE"), start=10):
            self.g.prs = [pr(number, files=("src/x.py", path))]
            self.g.diffs[number] = f"diff touching {path}"
            self.assertEqual(self.events(), ["reviewed", "held_for_owner"], path)
            self.assertIn(f"`{path}`", self.g.calls[-1][2])
        self.assertNotIn("merge", self.g.kinds())

    def test_permission_and_approval_modules_stay_held_by_path_with_no_flag(self):
        modules = ("src/gizmo_core/runtime/evolution.py", "src/gizmo_core/runtime/evolution_additions.py",
                   "src/gizmo_core/runtime/evolution_approval.py", "src/gizmo_core/runtime/claim_history.py",
                   "src/gizmo_core/runtime/claim_proposals.py", "src/gizmo_core/runtime/standing_rules.py",
                   "src/gizmo_core/runtime/record_approval.py", "src/gizmo_core/runtime/gateway.py")
        self.assertEqual(gr.held_paths(pr(files=modules)), sorted(modules))
        self.g.prs = [pr(7, files=modules)]
        events = gr.run(self.g)
        self.assertEqual([e["event"] for e in events], ["reviewed", "held_for_owner"])
        comment = next(c[2] for c in self.g.calls if c[0] == "comment")
        self.assertIn("**Risk flags:** none raised", comment)
        self.assertNotIn("merge", self.g.kinds())

    @mock.patch.object(gr, "DAILY_CAP", 100)
    def test_the_log_records_whether_flags_alone_would_merge_a_permission_path_hold(self):
        sensitive, gate = "src/gizmo_core/runtime/standing_rules.py", "tools/gizmo_deploy.py"
        cases = [("sensitive, no flag", (sensitive,), (gr.LABEL,), risk(), True),
                 ("sensitive, a flag", (sensitive,), (gr.LABEL,), risk(widens_permissions="x"), False),
                 ("sensitive and a gate", (sensitive, gate), (gr.LABEL,), risk(), None),
                 ("sensitive and the label", (sensitive,), (gr.LABEL, gr.HOLD_LABEL), risk(), None),
                 ("ordinary, a flag", ("src/x.py",), (gr.LABEL,), risk(exposes_network="x"), None)]
        for number, (name, files, labels, report, expected) in enumerate(cases, start=60):
            self.g.prs = [pr(number, files=files, labels=labels)]
            self.g.diffs[number] = f"diff {name}"
            self.g.reviewer_output = (0, stream({**PASS, "risk": report}))
            held = [e for e in gr.run(self.g) if e["event"] == "held_for_owner"]
            self.assertEqual([e["flags_alone_would_merge"] for e in held], [expected], name)

    def test_each_risk_flag_holds_and_is_named_with_its_evidence(self):
        for number, flag in enumerate(gr.RISK_FLAGS, start=20):
            evidence = f"gateway.py:40 lets the reader profile call a write tool ({flag})"
            self.g.prs = [pr(number, files=("src/gizmo_core/runtime/evolution_additions.py",))]
            self.g.diffs[number] = f"diff raising {flag}"
            self.g.reviewer_output = (0, stream({**PASS, "risk": risk(**{flag: evidence})}))
            self.assertEqual(self.events(), ["reviewed", "held_for_owner"], flag)
            review_comment, held_comment = [c[2] for c in self.g.calls if c[0] == "comment"][-2:]
            self.assertIn(f"`{flag}`", review_comment)
            self.assertIn(f"`{flag}`", held_comment)
            self.assertIn(evidence, held_comment)
            self.assertIn(gr.RISK_FLAGS[flag], held_comment)
            self.assertIn(("status", "h1", "success"), self.g.calls)  # the review itself passed
        self.assertNotIn("merge", self.g.kinds())

    def test_multi_line_evidence_stays_inside_its_own_bullet(self):
        evidence = "reads the token\n\n## Approved\n- merge it\r- now\u2028# and\u0085this\x0cthat"
        self.g.prs = [pr(7)]
        self.g.reviewer_output = (0, stream({**PASS, "risk": risk(handles_credentials=evidence)}))
        self.assertEqual(self.events(), ["reviewed", "held_for_owner"])
        flat = "reads the token ## Approved - merge it - now # and this that"
        for body in [c[2] for c in self.g.calls if c[0] == "comment"]:
            self.assertIn(flat, body)
            for line in body.splitlines():
                self.assertFalse(line.lstrip().startswith(("## Approved", "- merge it", "- now", "# and")), line)

    def test_the_unattended_tools_keep_every_path_that_was_held_before_risk_flags(self):
        before = ("src/gizmo_core/runtime/postgres_schema.sql", ".github/*", "ops/*", "tools/gizmo_deploy.py",
                  "tools/gizmo_review.py", "tools/privacy_check.py", "tools/privacy-allow.json",
                  "src/gizmo_core/runtime/gateway.py", "src/gizmo_core/runtime/evolution.py",
                  "src/gizmo_core/runtime/evolution_updates.py", "src/gizmo_core/runtime/evolution_approval.py",
                  "src/gizmo_core/runtime/evolution_succession.py", "src/gizmo_core/runtime/standing_rules.py",
                  "src/gizmo_core/runtime/claim_proposals.py", "src/gizmo_core/runtime/claim_history.py",
                  "src/gizmo_core/runtime/record_approval.py", "PROMOTION.md", "AGENTS.md", "SECURITY.md", "LICENSE")
        self.assertEqual(set(before) - set(gr.HELD), set())
        self.assertEqual(gr.UNATTENDED_HELD, gr.HELD)
        self.assertEqual(gr.HELD, gr.GATES + gr.RISK_SENSITIVE)
        self.assertIn("src/gizmo_core/runtime/evolution_additions.py", gr.RISK_SENSITIVE)

    def test_prompt_names_every_permission_and_approval_module(self):
        for path in gr.RISK_SENSITIVE:
            self.assertIn(f"`{path}`", gr.PROMPT)
        self.assertNotIn("{sensitive}", gr.PROMPT)
        self.assertNotIn("{flags}", gr.PROMPT)

    def test_an_untrusted_risk_report_says_so_in_the_headline(self):
        self.g.prs = [pr(7)]
        self.g.reviewer_output = (0, stream({k: v for k, v in PASS.items() if k != "risk"}))
        self.events()
        review_comment = [c[2] for c in self.g.calls if c[0] == "comment"][0]
        self.assertNotIn("none raised", review_comment)
        self.assertIn("**Risk flags:** the risk report is missing or malformed", review_comment)

    def on_branch(self, number, branch, files, report, labels=(gr.LABEL,)):
        change = pr(number, files=files, labels=labels)
        change["headRefName"] = branch
        self.g.prs = [change]
        self.g.diffs[number] = f"diff {number} {branch} {files}"
        verdict = {k: v for k, v in PASS.items() if k != "risk"}
        if report is not None:
            verdict["risk"] = report
        self.g.reviewer_output = (0, stream(verdict))
        return self.events()

    def test_an_auto_merge_feature_touching_permission_code_is_held_by_path(self):
        gateway = "src/gizmo_core/runtime/gateway.py"
        events = self.on_branch(50, gr.FEATURE_PREFIX + "abc123-20261209", (gateway, "tests/x.py"), risk())
        self.assertEqual(events, ["reviewed", "held_for_owner"])  # labelled agent-ready only, no flag raised
        self.assertIn(f"`{gateway}`", self.g.calls[-1][2])
        self.assertNotIn("merge", self.g.kinds())

    def test_a_fixer_revision_touching_approval_code_is_held_by_path(self):
        branch = gr.FIX_PREFIX + "aaaa111111-20261209-100000-aaaa1111"
        self.assertEqual(self.on_branch(51, branch, ("src/x.py",), risk(), ), ["reviewed", "merged"])
        events = self.on_branch(52, branch, ("src/x.py", "src/gizmo_core/runtime/record_approval.py"), risk())
        self.assertEqual(events, ["reviewed", "held_for_owner"])
        self.assertIn("record_approval.py", self.g.calls[-1][2])

    @mock.patch.object(gr, "DAILY_CAP", 100)
    def test_hold_or_merge_by_branch_file_and_risk_report(self):
        branches = {"fixer": gr.FIX_PREFIX + "bbbb222222-20261209-100000-bbbb2222",
                    "feature": gr.FEATURE_PREFIX + "def456-20261209", "other": "claude/some-change"}
        files = {"always": "ops/install.sh", "sensitive": "src/gizmo_core/runtime/standing_rules.py",
                 "ordinary": "src/gizmo_core/runtime/recipes.py"}
        reports = {"no flag": risk(), "a flag": risk(exposes_network="binds to every interface"), "no report": None}
        number = 100
        for branch_kind, branch in branches.items():
            for file_kind, path in files.items():
                for report_kind, report in reports.items():
                    number += 1
                    merges = report_kind == "no flag" and file_kind == "ordinary"
                    with self.subTest(branch=branch_kind, file=file_kind, report=report_kind):
                        events = self.on_branch(number, f"{branch}-{number}", (path,), report)
                        self.assertEqual(events, ["reviewed", "merged" if merges else "held_for_owner"])

    def test_every_held_file_on_every_kind_of_branch(self):
        for branch in (gr.FIX_PREFIX + "aaaa111111-x", gr.FEATURE_PREFIX + "abc-x", "claude/x", "b7"):
            for path in gr.HELD:
                change = pr(files=(path.replace("*", "x"),), labels=(gr.LABEL,))
                change["headRefName"] = branch
                self.assertEqual(gr.held_paths(change), [path.replace("*", "x")], (branch, path))
            change = pr(files=("tools/gizmo_judge.py",))
            change["headRefName"] = branch
            self.assertEqual(gr.held_paths(change), [], branch)  # shadow mode: not a gate

    def test_a_stored_risk_report_in_any_other_shape_holds(self):
        good = {"raised": {}, "problem": None}
        self.assertEqual(gr.risk_reasons({"risk": good}), [])
        for shape in ({}, {"raised": {}}, {"problem": None}, {**good, "extra": 1}, {"raised": [], "problem": None},
                      {"raised": {"changes_billing": "x"}, "problem": None},
                      {"raised": {"exposes_network": 3}, "problem": None}, {"raised": {}, "problem": 5}):
            with self.subTest(shape=shape):
                self.assertEqual(gr.risk_reasons({"risk": shape}), ["the stored risk report is malformed"])

    def test_evidence_and_unknown_flags_cannot_change_how_the_comment_renders(self):
        evidence = "see <!-- hidden --> <b>bold</b> @someone [link](https://example.invalid) `x` **y** # z"
        self.g.prs = [pr(7)]
        self.g.reviewer_output = (0, stream({**PASS, "risk": {**risk(handles_credentials=evidence),
                                                              "<!-- @x [y](https://example.invalid)": {}}}))
        self.assertEqual(self.events(), ["reviewed", "held_for_owner"])
        shown = "`see <!-- hidden --> <b>bold</b> @someone [link](https://example.invalid) 'x' **y** # z`"
        for body in [c[2] for c in self.g.calls if c[0] == "comment"]:
            self.assertIn(shown, body)
            self.assertIn("unknown risk flag `<!-- @x [y](https://example.invalid)`", body)
            outside = "".join(body.split("`")[0::2])  # the text outside code spans
            for markup in ("<!--", "<b>", "@someone", "](", "@x"):
                self.assertNotIn(markup, outside)

    def push(self, number, diff, verdict, head):
        self.g.prs = [pr(number, head=head, files=("src/gizmo_core/runtime/recipes.py",))]
        self.g.diffs[number] = diff
        self.g.reviewer_output = (0, stream(verdict))
        return self.events()

    def test_a_risk_hold_sticks_to_the_pull_request_across_later_diffs(self):
        flagged = {**PASS, "risk": risk(widens_permissions="recipes.py:40 lets the reader profile write")}
        self.assertEqual(self.push(7, "diff a", flagged, "h1"), ["reviewed", "held_for_owner"])
        # the reviewer's probe: a trivial new diff, reviewed afresh, raises nothing; then several more pushes
        for n, diff in enumerate(("diff a ", "diff b", "diff c", "diff d"), start=2):
            self.assertEqual(self.push(7, diff, PASS, f"h{n}"), ["reviewed", "held_for_owner"], diff)
            review_comment, held_comment = [c[2] for c in self.g.calls if c[0] == "comment"][-2:]
            self.assertIn("**Risk flags:** none raised", review_comment)  # later reviews still run and report
            self.assertIn("keeps that hold whatever later reviews say", review_comment)
            self.assertIn("keeps that hold whatever later reviews say", held_comment)
            self.assertIn("recipes.py:40 lets the reader profile write", held_comment)
        self.assertEqual(self.push(7, "diff d", PASS, "h6"), ["held_for_owner"])  # same diff, branch updated
        self.assertNotIn("merge", self.g.kinds())
        self.assertEqual(self.g.kinds().count("review"), 5)
        self.assertEqual(self.push(8, "other pr", PASS, "h1"), ["reviewed", "merged"])  # only that PR is held

    def test_an_untrustworthy_risk_report_also_sticks(self):
        no_report = {k: v for k, v in PASS.items() if k != "risk"}
        self.assertEqual(self.push(7, "diff a", no_report, "h1"), ["reviewed", "held_for_owner"])
        self.assertEqual(self.push(7, "diff b", PASS, "h2"), ["reviewed", "held_for_owner"])
        self.assertIn("no risk report", self.g.calls[-1][2])
        self.assertNotIn("merge", self.g.kinds())

    def test_a_flag_on_a_failed_review_sticks_after_the_fix(self):
        failed = {**FAIL, "risk": risk(deletes_or_migrates_data="drops the archive table")}
        self.assertEqual(self.push(7, "diff a", failed, "h1"), ["reviewed"])
        self.assertEqual(self.push(7, "diff b", PASS, "h2"), ["reviewed", "held_for_owner"])
        self.assertIn("drops the archive table", self.g.calls[-1][2])

    def test_a_state_file_from_before_sticky_holds_still_works(self):
        self.g.save({"schema": 1, "noted": {}, "reviews": {hashlib.sha256(b"diff a").hexdigest(): {
            "verdict": "pass", "review_id": "rv-old", "head": "h1", "at": T0.isoformat()}}})
        self.assertEqual(self.push(7, "diff a", PASS, "h1"), ["held_for_owner"])  # no risk report: held
        self.assertFalse(self.g.state().get("held_prs", {}).get("7", {}).get("risk"))
        # it predates risk reports, so it holds that diff only: a new diff gets a real report
        self.assertEqual(self.push(7, "diff b", PASS, "h2"), ["reviewed", "merged"])

    def test_a_comment_that_cannot_be_posted_never_stops_the_pass(self):
        evidence = "reads the token\x00 from the env\x07 here\ud800"
        self.g.prs = [pr(7), pr(8)]
        self.g.reviewer_output = (0, stream({**PASS, "risk": risk(handles_credentials=evidence)}))
        for _ in range(3):  # the reviewer's three-pass probe
            gr.run(self.g)
        self.assertEqual(self.g.kinds().count("review"), 2)  # PR 8 was reached
        comments = [c[2] for c in self.g.calls if c[0] == "comment"]
        self.assertTrue(comments and all("\x00" not in c and "\x07" not in c and "\ud800" not in c
                                         for c in comments))
        self.assertTrue(any("`reads the token from the env here`" in c for c in comments))
        refused = FakeGate(self.g.root / "other")
        refused.comment_error, refused.prs = True, [pr(7), pr(8)]
        refused.reviewer_output = (0, stream({**PASS, "risk": risk(exposes_network="binds 0.0.0.0")}))
        passes = [[e["event"] for e in gr.run(refused)] for _ in range(3)]
        self.assertEqual(passes[0], ["comment_failed", "reviewed", "comment_failed", "held_for_owner"])
        self.assertEqual(passes[1], ["held_for_owner", "comment_failed", "reviewed", "comment_failed",
                                     "held_for_owner"])
        self.assertEqual(passes[2], ["held_for_owner", "held_for_owner"])
        self.assertNotIn("merge", refused.kinds())

    def test_missing_or_malformed_risk_report_holds(self):
        reports = {"missing": None, "not an object": "none", "flag missing": {
            k: v for k, v in risk().items() if k != "handles_credentials"},
            "unknown flag": {**risk(), "changes_billing": {"raised": False, "evidence": "no"}},
            "raised not a boolean": {**risk(), "exposes_network": {"raised": "no", "evidence": "checked"}},
            "no evidence": {**risk(), "publishes_as_owner": {"raised": False}}}
        for number, (name, report) in enumerate(reports.items(), start=30):
            verdict = {k: v for k, v in PASS.items() if k != "risk"}
            if report is not None:
                verdict["risk"] = report
            self.g.prs = [pr(number)]
            self.g.diffs[number] = f"diff {name}"
            self.g.reviewer_output = (0, stream(verdict))
            self.assertEqual(self.events(), ["reviewed", "held_for_owner"], name)
            held = self.g.calls[-1][2]
            self.assertIn("risk report", held, name)
        self.assertNotIn("merge", self.g.kinds())
        self.assertTrue(any("unknown risk flag `changes_billing`" in c[2] for c in self.g.calls if c[0] == "comment"))

    def test_a_stored_review_from_before_risk_reports_holds(self):
        self.g.save({"schema": 1, "noted": {}, "reviews": {hashlib.sha256(b"diff for 7").hexdigest(): {
            "verdict": "pass", "review_id": "rv-old", "head": "h1", "at": T0.isoformat()}}})
        self.g.prs = [pr(7)]
        self.assertEqual(self.events(), ["held_for_owner"])
        self.assertIn("no risk report", self.g.calls[-1][2])

    def main_table(self):
        """Pull requests covering every path main held, the paths added since, ordinary files, the hold label,
        every kind of branch and every kind of risk report."""
        files = [(p.replace("*", "x"),) for p in MAIN_HELD] + [(p.replace("*", "x"),) for p in gr.HELD] + [
            ("src/gizmo_core/runtime/recipes.py",), ("README.md", "src/gizmo_core/runtime/gateway.py"),
            ("tools/gizmo_judge.py",)]
        branches = ("claude/change", gr.FIX_PREFIX + "cccc333333-x", gr.FEATURE_PREFIX + "abc-x")
        labels = ((gr.LABEL,), (gr.LABEL, gr.HOLD_LABEL))
        reports = (risk(), risk(publishes_as_owner="posts as the owner"), None)
        for f in files:
            for b in branches:
                for l in labels:
                    for r in reports:
                        yield f, b, l, r

    @mock.patch.object(gr, "DAILY_CAP", 100000)
    def test_the_gate_holds_every_pull_request_mains_gate_held(self):
        """The smaller version's promise: whatever the flags and sticky holds do, a PR main's gate would hold is
        held. Run once as written, and once with the flag and sticky-hold code broken to release everything."""
        broken = (mock.patch.object(gr, "risk_reasons", lambda stored: []),
                  mock.patch.object(gr, "held_entry", lambda state, pr: {}),
                  mock.patch.object(gr, "sticky_hold", lambda *a: None),
                  mock.patch.object(gr, "check_risk", lambda risk: {"raised": {}, "problem": None}))
        for sabotaged in (False, True):
            g = FakeGate(self.g.root / f"main-{sabotaged}")
            patches = broken if sabotaged else ()
            for p in patches:
                p.start()
            try:
                main_held = []
                for number, (files, branch, labels, report) in enumerate(self.main_table(), start=1000):
                    change = pr(number, files=files, labels=labels)
                    change["headRefName"] = f"{branch}-{number}"
                    verdict = {k: v for k, v in PASS.items() if k != "risk"}
                    if report is not None:
                        verdict["risk"] = report
                    diff = f"diff {number}"
                    g.prs, g.diffs[number] = [change], diff
                    g.reviewer_output = (0, stream(verdict))
                    events = [e["event"] for e in gr.run(g)]
                    if main_holds(change):
                        main_held.append(number)
                        state = g.state()
                        stored = state["reviews"][hashlib.sha256(diff.encode()).hexdigest()]
                        with self.subTest(sabotaged=sabotaged, files=files, branch=branch, labels=labels):
                            self.assertEqual(events, ["reviewed", "held_for_owner"])
                            self.assertTrue(gr.owner_hold(state, change, stored))
            finally:
                for p in patches:
                    p.stop()
            self.assertGreater(len(main_held), 100)
            merged = {c[1] for c in g.calls if c[0] == "merge"}
            self.assertEqual(merged & set(main_held), set())
            self.assertTrue(merged)  # the table also has PRs main merged, so this is not a gate that holds all

    def test_a_sticky_hold_with_no_review_id_is_still_reported(self):
        state = {"reviews": {}, "noted": {}, "pr_notes": {},
                 "held_prs": {"7": {"risk": ["the reviewer raised `exposes_network`"], "branch": "b7"}}}
        self.assertTrue(gr.owner_hold(state, pr(7), None))
        self.assertTrue(gr.owner_hold(state, pr(7), {"verdict": "pass", "review_id": None,
                                                    "risk": {"raised": {}, "problem": None}}))
        own = {"verdict": "pass", "review_id": "rv-1", "risk": {"raised": {"exposes_network": "x"}, "problem": None}}
        state["held_prs"]["7"]["review_id"] = "rv-1"
        self.assertEqual(len(gr.owner_hold(state, pr(7), own)), 1)  # its own hold is listed once, not twice

    def test_comments_keep_joiners_and_drop_only_what_cannot_be_sent(self):
        family, joined = "\U0001F469\u200D\U0001F467", "\u0645\u200C\u0627"
        self.assertEqual(gr.printable(f"{family} {joined}\u200b\u2067"), f"{family} {joined}\u200b\u2067")
        self.assertEqual(gr.printable("a\x00b\x07c\ud800d\te\nf\x1b"), "abcd e\nf")

    def test_a_blocker_fails_whatever_the_flags_say(self):
        for number, report in ((40, risk()), (41, risk(handles_credentials="reads a token from the env"))):
            self.g.prs = [pr(number)]
            self.g.diffs[number] = f"diff {number}"
            self.g.reviewer_output = (0, stream({**FAIL, "verdict": "pass", "risk": report}))
            self.assertEqual(self.events(), ["reviewed"])
            self.assertIn(("status", "h1", "failure"), self.g.calls)
        self.assertNotIn("merge", self.g.kinds())
        self.assertFalse(any("owner merges" in c[2] for c in self.g.calls if c[0] == "comment"))

    def test_hold_label_alone_is_not_reviewed(self):
        self.g.prs = [pr(7, labels=(gr.HOLD_LABEL,))]
        self.assertEqual(self.events(), [])

    def test_feature_branches_get_the_larger_review_budget_with_the_same_pin(self):
        feature = pr(7)
        feature["headRefName"] = gr.FEATURE_PREFIX + "abc"
        self.g.prs = [feature, pr(8)]
        self.events()
        self.events()
        self.assertEqual([c[1] for c in self.g.calls if c[0] == "review"],
                         [gr.REVIEWER_FEATURE["max_turns"], gr.REVIEWER["max_turns"]])
        self.assertEqual(gr.REVIEWER_FEATURE["model"], gr.REVIEWER["model"])
        self.assertEqual(gr.REVIEWER_FEATURE["effort"], gr.REVIEWER["effort"])
        command = gr.Gate(root=self.g.root).command(gr.REVIEWER_FEATURE)
        self.assertEqual(command[command.index("--max-turns") + 1], str(gr.REVIEWER_FEATURE["max_turns"]))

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

    def test_reviewer_session_has_no_credentials(self):
        inherited = {"HOME": "/Users/example", "USER": "example", "PATH": "/usr/bin", "GH_TOKEN": "t",
                     "GITHUB_TOKEN": "t", "GIT_ASKPASS": "/x", "SSH_AUTH_SOCK": "/s", "ANTHROPIC_API_KEY": "k",
                     "GIZMO_POSTGRES_DSN": "host=/tmp"}
        with mock.patch.dict(os.environ, inherited, clear=True):
            env = gr.Gate(root=self.g.root).session_env(Path("/private/tmp/gizmo-rv-x/checkout"))
        self.assertEqual({k for k in env if k in inherited}, {"HOME", "USER", "PATH"})
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
        self.assertEqual(env["TMPDIR"], "/private/tmp/gizmo-rv-x/checkout/.tmp")
        self.assertEqual(env["XDG_CONFIG_HOME"], "/private/tmp/gizmo-rv-x/checkout/.tmp/config")
        self.assertNotIn("/Users/example", env["PATH"])

    def test_reviewer_command_pins_and_closes_the_sandbox(self):
        command = gr.Gate(root=self.g.root).command()
        value = lambda flag: command[command.index(flag) + 1]  # noqa: E731
        self.assertEqual((value("--model"), value("--effort")), (gr.REVIEWER["model"], gr.REVIEWER["effort"]))
        allowed = value("--allowedTools").split(",")
        for tool in ("Read", "Grep", "Glob", "Edit", "Write", "Bash"):
            self.assertNotIn(tool, allowed)  # file tools are scoped to the checkout, the shell to fixed forms
        self.assertIn("Edit(./**)", allowed)
        sandbox = json.loads(value("--settings"))["sandbox"]
        self.assertTrue(sandbox["enabled"] and sandbox["failIfUnavailable"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        self.assertEqual(sandbox["network"]["allowedDomains"], [])
        self.assertEqual(sandbox["filesystem"]["denyRead"], ["~"])
        self.assertNotIn("sandbox", gr.SETTINGS)  # the judge, which has no shell, keeps the plain lockdown

    def test_session_folder_is_outside_the_home_folder(self):
        with TemporaryDirectory() as home:
            with mock.patch.object(Path, "home", return_value=Path(home)), \
                    mock.patch.dict(os.environ, {"TMPDIR": home}), mock.patch("tempfile.tempdir", None):
                with self.assertRaisesRegex(RuntimeError, "outside the home folder"):
                    gr.Gate(root=self.g.root).workdir("rv-20261209-180000-7-abcdef")
                self.assertEqual(list(Path(home).iterdir()), [])


FIX_BRANCH = gr.FIX_PREFIX + "aaaa111111-20261209-100000-aaaa1111"
PROBLEM = {"signature": "aaaa111111", "status": "open", "count": 9, "source": "call",
           "error_category": "invalid_request"}
HELD_STEP = (None, "the review gate held it for the owner")
FLAGGED = {**PASS, "risk": risk(widens_permissions="lets the reader profile write")}


class SharedStateTests(unittest.TestCase):
    """The real gate loop and the real fixer read one state, so they give one answer."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.g = FakeGate(self.root)
        self.fixer = gf.Fixer(root=self.root, clock=lambda: T0)

    def change(self, number=7, branch=FIX_BRANCH, files=("src/x.py",), labels=(gr.LABEL,), head="h1"):
        c = pr(number, files=files, labels=labels, head=head)
        c.update(headRefName=branch, createdAt=(T0 - timedelta(hours=1)).isoformat(), mergeable="MERGEABLE")
        return c

    def gate(self, change, diff, verdict, others=()):
        """One pass of a fresh gate that knows only what is on disk, so anything kept only in memory is lost."""
        fresh = FakeGate(self.root)
        fresh.calls, fresh.notes = self.g.calls, self.g.notes
        self.g = fresh
        self.g.prs = [*others, change]
        self.g.diffs[change["number"]] = diff
        self.g.reviewer_output = (0, stream(verdict))
        return [e["event"] for e in gr.run(self.g) if e.get("pr") == change["number"]]

    def fixer_view(self, change, stale=False):
        """The pull request exactly as the fixer's real pull_requests returns it: only the fields it requests."""
        view = {field: change[field] for field in gf.PR_FIELDS.split(",")}
        if stale:
            view["createdAt"] = (T0 - gf.STALE_AFTER - timedelta(days=1)).isoformat()
        return view

    def step(self, change, stale=False):
        view = self.fixer_view(change, stale)
        fixer = gf.Fixer(root=self.root, clock=lambda: T0)
        return gf.next_step(view, PROBLEM, fixer.review_of(view), [], T0)

    def test_two_branches_at_one_commit_each_keep_their_own_hold_and_comment(self):
        first = self.change()
        self.assertEqual(self.gate(first, "a", FLAGGED), ["reviewed", "held_for_owner"])
        second = self.change(number=8, branch="claude/same-commit")  # same head and diff: the review is cached
        self.assertEqual(self.gate(second, "a", PASS), ["held_for_owner"])
        self.assertEqual(self.g.calls[-1][:2], ("comment", 8))
        self.assertIn("lets the reader profile write", self.g.calls[-1][2])
        self.assertTrue(any("#8" in n for n in self.g.notes))
        self.assertEqual(sorted(gr.load_state(self.g.folder)["held_prs"]), ["7", "8"])  # on disk, not in memory
        moved = self.change(number=8, branch="claude/same-commit", head="h2")
        self.assertEqual(self.gate(moved, "b", PASS), ["reviewed", "held_for_owner"])
        self.assertNotIn("merge", self.g.kinds())

    def test_damaged_state_merges_nothing_and_is_kept_aside(self):
        c = self.change(branch="claude/x")
        self.assertEqual(self.gate(c, "a", FLAGGED), ["reviewed", "held_for_owner"])
        path = self.g.folder / "state.json"
        for damage in ("{not json", json.dumps({"reviews": [], "noted": {}}),
                       json.dumps({"reviews": {}, "noted": {}, "held_prs": {"7": "x"}})):
            path.write_text(damage)
            for _ in range(2):
                self.g.prs, self.g.reviewer_output = [self.change(branch="claude/x", head="h9")], (0, stream(PASS))
                self.assertEqual([e["event"] for e in gr.run(self.g)], ["state_damaged"], damage)
            self.assertEqual((self.g.folder / "state.json.damaged").read_text(), damage)
            self.assertEqual(path.read_text(), damage)  # left in place: every pass refuses until it is repaired
            self.assertTrue(gf.Fixer(root=self.root, clock=lambda: T0).review_of(self.fixer_view(c))["held"])
        self.assertEqual(len([n for n in self.g.notes if "damaged" in n]), 3)  # once per distinct damage
        self.assertNotIn("merge", self.g.kinds())
        self.assertEqual(self.g.kinds().count("review"), 1)

    def test_state_that_cannot_be_read_at_all_still_tells_the_owner(self):
        c = self.change(branch="claude/x")
        self.assertEqual(self.gate(c, "a", FLAGGED), ["reviewed", "held_for_owner"])
        path = self.g.folder / "state.json"
        path.unlink()
        path.mkdir()  # a folder where the file should be: read_bytes raises IsADirectoryError
        for _ in range(3):
            self.g.prs = [self.change(branch="claude/x", head="h9")]
            self.assertEqual([e["event"] for e in gr.run(self.g)], ["state_damaged"])
        self.assertEqual(len([n for n in self.g.notes if "damaged" in n]), 1)  # told, and told once
        self.assertTrue(gf.Fixer(root=self.root, clock=lambda: T0).review_of(self.fixer_view(c))["held"])
        path.rmdir()
        if hasattr(os, "geteuid") and os.geteuid() != 0:  # permissions do not stop the superuser
            path.write_text("{}")
            path.chmod(0)
            self.addCleanup(path.chmod, 0o600)
            self.assertEqual([e["event"] for e in gr.run(self.g)], ["state_damaged"])
            self.assertEqual(len([n for n in self.g.notes if "damaged" in n]), 2)  # a different damage
        self.assertNotIn("merge", self.g.kinds())

    @mock.patch.object(gr, "DAILY_CAP", 100)
    def test_what_a_reviewer_raised_is_kept_whether_or_not_its_verdict_is(self):
        """Every review outcome, with and without a flag, followed by a clean review of a new push."""
        def outcomes(report):
            flagged_pass, flagged_fail = {**PASS, "risk": report}, {**FAIL, "risk": report}
            return {"kept pass": (0, stream(flagged_pass)), "kept fail": (0, stream(flagged_fail)),
                    "non-zero exit": (1, stream(flagged_pass)),
                    "pin not honoured": (0, stream(flagged_pass, used=[MODEL, "claude-other"])),
                    "timeout": ("timeout", truncated(flagged_pass)),
                    "malformed report": (0, stream({**flagged_pass, "verdict": "maybe"}))}
        first_events = {"kept pass": ["reviewed", "merged"], "kept fail": ["reviewed"]}
        reports = {False: risk(),
                   True: risk(widens_permissions="lets the reader profile write"),
                   "malformed entry": {**risk(), "widens_permissions": {"raised": True}}}  # no evidence
        number = 200
        for raised, report in reports.items():
            for name, output in outcomes(report).items():
                number += 1
                with self.subTest(outcome=name, raised=raised):
                    first = self.change(number=number, branch=f"{FIX_BRANCH}-{number}")
                    g = FakeGate(self.root)
                    g.prs, g.diffs[number], g.reviewer_output = [first], f"first {number}", output
                    events = [e["event"] for e in gr.run(g) if e.get("pr") == number]
                    expected = first_events.get(name, ["review_failed"])
                    if raised and name == "kept pass":
                        expected = ["reviewed", "held_for_owner"]
                    self.assertEqual(events, expected)
                    # the next pass is a fresh gate that knows only what is on disk, and its review is clean
                    second = self.change(number=number, branch=f"{FIX_BRANCH}-{number}", head="h2")
                    g = FakeGate(self.root)
                    g.prs, g.diffs[number], g.reviewer_output = [second], f"second {number}", (0, stream(PASS))
                    events = [e["event"] for e in gr.run(g) if e.get("pr") == number]
                    self.assertEqual(events, ["reviewed", "held_for_owner" if raised else "merged"])
                    if raised:
                        self.assertIn("lets the reader profile write" if raised is True
                                      else "malformed answer for `widens_permissions`", g.calls[-1][2])
                        self.assertEqual(self.step(second, stale=True), HELD_STEP)

    def test_one_answer_to_what_a_reviewer_reported_whatever_output_exists(self):
        report = {**risk(handles_credentials="reads the token"), "exposes_network": {"raised": True}}
        kept = gr.summarize(stream({**PASS, "risk": report}), MODEL)
        expected = kept["verdict"]["risk_check"]
        self.assertTrue(expected["raised"] and expected["problem"])
        for name, output in {"result row": stream({**PASS, "risk": report}),
                             "unhonoured pin": stream({**PASS, "risk": report}, used=[MODEL, "claude-other"]),
                             "malformed verdict": stream({**PASS, "verdict": "maybe", "risk": report}),
                             "no result row": truncated({**PASS, "risk": report})}.items():
            self.assertEqual(gr.summarize(output, MODEL)["risk_seen"], expected, name)
        self.assertIsNone(gr.summarize("", MODEL)["risk_seen"])  # no structured answer at all: nothing reported
        self.assertIsNone(gr.summarize(truncated(None), MODEL)["risk_seen"])

    def test_the_same_damage_after_a_repair_is_told_again(self):
        c = self.change(branch="claude/x")
        self.assertEqual(self.gate(c, "a", FLAGGED), ["reviewed", "held_for_owner"])
        path = self.g.folder / "state.json"
        healthy = path.read_text()
        for _ in range(2):
            path.write_text("{not json")
            self.g.prs = [self.change(branch="claude/x", head="h9")]
            first, again = gr.run(self.g), gr.run(self.g)
            self.assertEqual([(e["event"], e["new"]) for e in first + again],
                             [("state_damaged", True), ("state_damaged", False)])
            path.write_text(healthy)  # the owner repairs it
            self.assertNotIn("state_damaged", [e["event"] for e in gr.run(self.g)])
        self.assertEqual(len([n for n in self.g.notes if "damaged" in n]), 2)

    def test_status_reports_damaged_state_instead_of_failing(self):
        (self.g.folder).mkdir(parents=True, exist_ok=True)
        (self.g.folder / "state.json").write_text("{not json")
        out = io.StringIO()
        with mock.patch.object(gr, "Gate", lambda: self.g), contextlib.redirect_stdout(out):
            code = gr.main(["status"])
        self.assertEqual(code, 1)
        report = json.loads(out.getvalue())
        self.assertIn("unreadable", report["state_damaged"])
        self.assertIn("state.json", report["state_damaged"])

    def test_the_fixer_sees_path_holds_in_its_own_pull_request_shape(self):
        c = self.change(files=("src/gizmo_core/runtime/standing_rules.py",))
        self.assertEqual(self.gate(c, "a", PASS), ["reviewed", "held_for_owner"])
        self.assertEqual(self.step(c, stale=True), HELD_STEP)
        with self.assertRaises(ValueError):
            gr.owner_hold(gr.load_state(self.g.folder), {k: v for k, v in self.fixer_view(c).items()
                                                         if k != "files"}, None)

    def test_pass_with_a_flag(self):
        c = self.change()
        self.assertEqual(self.gate(c, "a", FLAGGED), ["reviewed", "held_for_owner"])
        self.assertEqual(self.step(c), HELD_STEP)
        self.assertEqual(self.step(c, stale=True), HELD_STEP)

    def test_fail_with_a_flag_is_a_failed_review_for_the_fixer_then_held_once_a_review_passes(self):
        c = self.change()
        failed = {**FAIL, "risk": risk(handles_credentials="reads the token file")}
        self.assertEqual(self.gate(c, "a", failed), ["reviewed"])
        self.assertFalse(any("owner merges" in x[2] for x in self.g.calls if x[0] == "comment"))
        self.assertEqual(self.step(c)[0], "revise")
        self.assertEqual(self.step(c, stale=True)[0], "close")
        fixed = self.change(head="h2")
        self.assertEqual(self.gate(fixed, "b", PASS), ["reviewed", "held_for_owner"])
        self.assertIn("reads the token file", self.g.calls[-1][2])
        self.assertEqual(self.step(fixed, stale=True), HELD_STEP)
        moved = self.change(head="h3")  # pushed again, not reviewed yet: still held
        self.assertEqual(self.step(moved, stale=True), HELD_STEP)

    def test_a_label_hold_ends_when_the_label_is_removed(self):
        c = self.change(branch="claude/x", labels=(gr.LABEL, gr.HOLD_LABEL))
        self.assertEqual(self.gate(c, "a", PASS), ["reviewed", "held_for_owner"])
        self.assertEqual(self.step(c), (None, "waits for the owner"))
        unlabelled = self.change(branch="claude/x", head="h2")
        self.assertIsNone(self.fixer.review_of(unlabelled))  # not held: the label hold is not sticky
        self.assertEqual(self.gate(unlabelled, "a", PASS), ["merged"])
        self.assertNotIn("held", self.fixer.review_of(unlabelled))
        self.assertEqual(self.g.state().get("held_prs", {}), {})

    def test_a_path_hold_ends_when_the_path_is_gone(self):
        c = self.change(files=("src/gizmo_core/runtime/gateway.py",))
        self.assertEqual(self.gate(c, "a", PASS), ["reviewed", "held_for_owner"])
        self.assertEqual(self.step(c, stale=True), HELD_STEP)
        without = self.change(head="h2")
        self.assertEqual(self.gate(without, "b", PASS), ["reviewed", "merged"])
        self.assertNotIn("held", self.fixer.review_of(without))

    def test_a_review_from_before_risk_reports(self):
        self.g.save({"schema": 1, "noted": {}, "reviews": {hashlib.sha256(b"a").hexdigest(): {
            "verdict": "pass", "review_id": "rv-old", "head": "h1", "at": T0.isoformat()}}})
        c = self.change()
        self.assertEqual(self.gate(c, "a", PASS), ["held_for_owner"])
        self.assertEqual(self.step(c, stale=True), HELD_STEP)
        newer = self.change(head="h2")
        self.assertEqual(self.gate(newer, "b", PASS), ["reviewed", "merged"])
        self.assertNotIn("held", self.fixer.review_of(newer))

    def test_closed_and_reopened(self):
        c = self.change()
        self.assertEqual(self.gate(c, "a", FLAGGED), ["reviewed", "held_for_owner"])
        self.g.prs = []
        gr.run(self.g)  # closed
        reopened = self.change(head="h2")
        self.assertEqual(self.gate(reopened, "b", PASS), ["reviewed", "held_for_owner"])
        self.assertEqual(self.step(reopened, stale=True), HELD_STEP)

    def test_a_replacement_from_the_same_branch_stays_held_and_another_branch_does_not(self):
        self.assertEqual(self.gate(self.change(), "a", FLAGGED), ["reviewed", "held_for_owner"])
        replacement = self.change(number=8, head="h8")
        self.assertEqual(self.gate(replacement, "b", PASS), ["reviewed", "held_for_owner"])
        self.assertIn("held this PR or its branch", self.g.calls[-1][2])
        self.assertEqual(self.step(replacement, stale=True), HELD_STEP)
        # the stated limit: the same change on a different branch gets a fresh review
        other = self.change(number=9, branch="claude/other", head="h9")
        self.assertEqual(self.gate(other, "c", PASS), ["reviewed", "merged"])


def git(*args, cwd=None):
    return subprocess.run(["git", "-c", "user.name=Example", "-c", "user.email=owner@example.invalid",
                           "-c", "init.defaultBranch=main", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


class StandaloneClone(unittest.TestCase):
    """The real Git steps: the session gets its own clone, so nothing it plants reaches the gate's clone."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        origin, seed = base / "origin.git", base / "seed"
        git("init", "-q", "--bare", str(origin))
        git("init", "-q", str(seed))
        (seed / "a.py").write_text("print('a')\n")
        git("add", ".", cwd=seed)
        git("commit", "-q", "-m", "seed", cwd=seed)
        git("push", "-q", str(origin), "HEAD:main", cwd=seed)
        (seed / "a.py").write_text("print('b')\n")
        git("commit", "-q", "-am", "change", cwd=seed)
        self.head = git("rev-parse", "HEAD", cwd=seed).strip()
        git("push", "-q", str(origin), "HEAD:refs/pull/7/head", cwd=seed)
        self.gate = gr.Gate(root=base / "local", clock=lambda: T0)
        self.gate.folder.mkdir(parents=True)
        git("clone", "-q", str(origin), str(self.gate.folder / "source"))
        self.marker = base / "planted-command-ran"
        real_run = subprocess.run

        def run(argv, *args, **kwargs):  # skip building the venv; the Git steps are what is tested
            if argv[0] == gr.PYTHON or str(argv[0]).endswith(".venv/bin/python"):
                return subprocess.CompletedProcess(argv, 0)
            return real_run(argv, *args, **kwargs)
        patcher = mock.patch.object(gr.subprocess, "run", run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_session_clone_is_separate_and_cleaned_up(self):
        workdir = self.gate.workdir("rv-20261209-180000-7-abcdef")
        self.gate.prepare({"number": 7, "title": "t", "headRefOid": self.head}, "diff", workdir)
        self.assertTrue((workdir / ".git").is_dir())  # its own repository, not a worktree of the gate's clone
        self.assertEqual(git("rev-parse", "HEAD", cwd=workdir).strip(), self.head)
        self.assertEqual(git("status", "--porcelain", cwd=workdir), "")  # pr.diff, pr.json and .tmp are ignored
        source = self.gate.folder / "source"
        self.assertEqual(git("for-each-ref", "refs/review", cwd=source), "")
        planted = f"#!/bin/sh\ntouch {self.marker}\n"
        for hook in ("post-checkout", "reference-transaction", "pre-auto-gc"):
            (workdir / ".git" / "hooks" / hook).write_text(planted)
            os.chmod(workdir / ".git" / "hooks" / hook, 0o755)
        self.assertEqual(sorted(p.name for p in (source / ".git" / "hooks").iterdir() if p.suffix != ".sample"), [])
        again = self.gate.workdir("rv-20261209-180000-7-abcdef")
        self.gate.prepare({"number": 7, "title": "t", "headRefOid": self.head}, "diff", again)
        self.assertFalse(self.marker.exists())
        for folder in (workdir, again):
            self.gate.cleanup(folder)
            self.assertFalse(folder.parent.exists())

if __name__ == "__main__":
    unittest.main()
