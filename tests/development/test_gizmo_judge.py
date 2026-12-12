"""The shadow-mode judge: questions, budget, pin check, read-only access and the agreement report, with
GitHub and the judge session faked and fictional data only."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import gizmo_judge as gj

T0 = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)
MODEL = gj.JUDGE["model"]


def stream(verdict, model=MODEL, used=None):
    rows = [{"type": "system", "subtype": "init", "model": model},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": f"mcp__{gj.SERVER}__get_context"}]}},
            {"type": "result", "subtype": "success", "num_turns": 6, "modelUsage": {m: {} for m in (used or [model])},
             "structured_output": verdict, "usage": {"input_tokens": 10, "output_tokens": 20}}]
    return "\n".join(json.dumps(r) for r in rows)


MERGE = {"verdict": "decide", "answer": "merge", "citations": ["repo/AGENTS.md:12", "rec-fictional-1"],
         "reasoning": "The owner merges agent fixes that pass review.", "question_back": None}
HOLD = {"verdict": "hold", "answer": None, "citations": [], "reasoning": "Touches a held path.", "question_back": None}


def pr(number, labels=(), author=gj.OWNER, fork=False, created="2026-12-09T10:00:00Z"):
    return {"number": number, "title": f"Change {number}", "body": "", "author": {"login": author},
            "isCrossRepository": fork, "baseRefName": "main", "labels": [{"name": l} for l in labels],
            "files": [{"path": "src/x.py"}], "createdAt": created}


class FakeJudge(gj.Judge):
    def __init__(self, root):
        super().__init__(root=root, clock=lambda: T0)
        self.pulls, self.calls = [], []
        self.session_output = (0, stream(MERGE))
        self.ready = True
        self.gh = self.fake_gh

    def fake_gh(self, *args):
        self.calls.append(("gh",) + args[:2])
        if args[:2] == ("pr", "list"):
            return json.dumps(self.pulls)
        return "diff --git a/x b/x"

    def workspace_ready(self):
        return self.ready

    def workdir(self, run_id):
        return self.root / "work" / run_id

    def prepare(self, question, workdir):
        self.calls.append(("prepare", question["id"]))

    def run_judge(self, workdir):
        self.calls.append(("judge",))
        return self.session_output

    def cleanup(self, workdir):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.judge = FakeJudge(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def sessions(self):
        return sum(1 for c in self.judge.calls if c[0] == "judge")


class Questions(Base):
    def test_unlabelled_and_held_prs_are_questions_and_others_are_not(self):
        self.judge.pulls = [pr(1), pr(2, labels=(gj.LABEL,)), pr(3, labels=(gj.LABEL,)), pr(4, author="someone-else"),
                            pr(5, fork=True)]
        review = self.judge.root / "review"
        review.mkdir()
        (review / "review-log.jsonl").write_text(json.dumps({"event": "held_for_owner", "pr": 3}) + "\n")
        ids = [q["id"] for q in self.judge.questions()]
        self.assertEqual(sorted(ids), ["pr-1", "pr-3"])

    def test_problems_the_fixer_handed_back_and_still_untriaged(self):
        fix = self.judge.root / "fix"
        (fix / "ledger" / "fx-1").mkdir(parents=True)
        (fix / "ledger" / "fx-1" / "run.json").write_text(json.dumps({"outcome": {"summary": "The refusal is right.",
                                                                                  "test": "none"}}))
        (fix / "state.json").write_text(json.dumps({"attempts": {
            "aaaa111111": [{"at": "2026-12-09T09:00:00+00:00", "run": "fx-1", "outcome": "correct_refusal"}],
            "bbbb222222": [{"at": "2026-12-09T09:00:00+00:00", "run": "fx-2", "outcome": "pr", "pr": 4}],
            "cccc333333": [{"at": "2026-12-09T09:00:00+00:00", "run": "fx-3", "outcome": "not_fixed"}]}}))
        problems = self.judge.root / "problems"
        problems.mkdir()
        (problems / "state.json").write_text(json.dumps({"problems": {"cccc333333": {"status": "wontfix"}}}))
        found = self.judge.questions()
        self.assertEqual([(q["source"], q["subject"]) for q in found], [("problem", "aaaa111111")])
        self.assertEqual(found[0]["fixer_summary"], "The refusal is right.")


def found(sig, status="open", count=3, category="invalid_request", marked_at=None, note=None, first_seen="2026-12-09T08:00:00+00:00"):
    return {"signature": sig, "source": "call", "tool": "capture_file", "error_category": category,
            "pattern": f"pattern {sig}", "count": count, "status": status, "first_seen": first_seen,
            "last_seen": "2026-12-09T09:00:00+00:00", "builds": {}, "apps": {}, "profiles": {}, "frames": [],
            "samples": [{"ts": "2026-12-09T09:00:00+00:00", "message": f"pattern {sig}"}], "note": note,
            "marked_at": marked_at}


class Triage(Base):
    def setUp(self):
        super().setUp()
        self.judge.problems_found = []
        self.judge.all_problems = lambda: self.judge.problems_found

    def test_new_untriaged_problems_are_asked_before_the_fixer_tries_them(self):
        self.judge.problems_found = [
            found("aaaa111111"),                                          # new: asked
            found("bbbb222222"),                                          # the fixer already tried it
            found("cccc333333", status="expected", marked_at="2026-12-09T07:00:00+00:00", note="caller error"),
            found("dddd444444", status="regressed"),                      # fixed before: straight to the fixer
            found("eeee555555", category="Conflict", count=2),            # a retry the app handles
            found("ffff666666", category="Conflict", count=gj.gizmo_fix.CONFLICT_SPIKE),  # spiking: asked
        ]
        (self.judge.root / "fix").mkdir()
        (self.judge.root / "fix" / "state.json").write_text(json.dumps({"attempts": {
            "bbbb222222": [{"at": "2026-12-09T09:00:00+00:00", "run": "fx-1", "outcome": "pr", "pr": 4}]}}))
        asked = [q for q in self.judge.questions() if q["source"] == "triage"]
        self.assertEqual([q["subject"] for q in asked], ["aaaa111111", "ffff666666"])
        question = asked[0]
        self.assertEqual(question["id"], "triage-aaaa111111")
        self.assertIn("# Gizmo problem aaaa111111", question["brief"])
        self.assertEqual(question["precedents"], [{"cite": "triage:cccc333333", "status": "expected", "note": "caller error",
                                                   "tool": "capture_file", "error_category": "invalid_request",
                                                   "pattern": "pattern cccc333333"}])

    def test_a_triage_prediction_is_recorded_and_nothing_is_marked(self):
        self.judge.problems_found = [found("aaaa111111")]
        self.judge.session_output = (0, stream({"verdict": "decide", "answer": "expected", "reasoning": "A caller error.",
                                                "citations": ["triage:cccc333333"], "question_back": None}))
        row = gj.run(self.judge)
        self.assertEqual((row["event"], row["question"], row["answer"]), ("predicted", "triage-aaaa111111", "expected"))
        self.assertFalse((self.judge.root / "problems" / "state.json").exists())

    def test_a_triage_answer_outside_fix_expected_or_wontfix_becomes_a_hold(self):
        verdict = gj.summarize(stream({**MERGE, "answer": "keep_open"}), MODEL, "triage")["verdict"]
        self.assertEqual(verdict["verdict"], "hold")


class Shadow(Base):
    def test_a_prediction_is_recorded_and_nothing_is_acted_on(self):
        self.judge.pulls = [pr(1)]
        row = gj.run(self.judge)
        self.assertEqual((row["event"], row["verdict"], row["answer"]), ("predicted", "decide", "merge"))
        self.assertEqual([p["question"] for p in self.judge.predictions()], ["pr-1"])
        self.assertEqual({c[1:3] for c in self.judge.calls if c[0] == "gh"}, {("pr", "list")})
        self.assertEqual(oct((self.judge.folder / "predictions.jsonl").stat().st_mode & 0o777), "0o600")
        self.assertEqual(gj.run(self.judge)["event"], "idle")  # each question is predicted once

    def test_github_access_is_read_only(self):
        gh = gj.GitHub()
        for args in (("pr", "merge", "1"), ("pr", "comment", "1"), ("pr", "edit", "1"), ("api", "-X", "POST"),
                     ("pr", "review", "1"), ("label", "create", "x")):
            with self.assertRaises(PermissionError):
                gh(*args)

    def test_one_session_per_run_and_daily_cap(self):
        self.judge.pulls = [pr(n, created=f"2026-12-09T0{n}:00:00Z") for n in range(1, 9)]
        for minute in range(gj.DAILY_CAP):
            self.judge.clock = lambda m=minute: T0 + timedelta(minutes=m)
            self.judge.pulls.append(pr(100 + minute))
            self.assertEqual(gj.run(self.judge)["event"], "predicted")
        self.assertEqual(self.sessions(), gj.DAILY_CAP)
        row = gj.run(self.judge)
        self.assertEqual((row["event"], row["used"]), ("waiting_daily_cap", gj.DAILY_CAP))
        self.assertEqual(self.sessions(), gj.DAILY_CAP)

    def test_oldest_question_first(self):
        self.judge.pulls = [pr(2, created="2026-12-09T12:00:00Z"), pr(1, created="2026-12-08T12:00:00Z")]
        self.assertEqual(gj.run(self.judge)["question"], "pr-1")

    def test_unpinned_model_records_no_prediction(self):
        self.judge.pulls = [pr(1)]
        self.judge.session_output = (0, stream(MERGE, model="claude-other-model"))
        row = gj.run(self.judge)
        self.assertEqual((row["event"], row["pin"]), ("judge_failed", False))
        self.assertEqual(self.judge.predictions(), [])
        self.judge.session_output = (0, stream(MERGE, used=[MODEL, "claude-other-model"]))
        self.assertEqual(gj.run(self.judge)["event"], "judge_failed")

    def test_a_decision_without_citation_or_allowed_answer_becomes_a_hold(self):
        self.judge.pulls = [pr(1), pr(2, created="2026-12-09T11:00:00Z")]
        self.judge.session_output = (0, stream({**MERGE, "citations": []}))
        self.assertEqual(gj.run(self.judge)["verdict"], "hold")
        self.judge.session_output = (0, stream({**MERGE, "answer": "rewrite it"}))
        self.assertEqual(gj.run(self.judge)["verdict"], "hold")

    def test_kill_switch_and_missing_workspace(self):
        self.judge.pulls = [pr(1)]
        self.judge.ready = False
        self.assertEqual(gj.run(self.judge)["event"], "no_workspace")
        (self.judge.root / "automerge.disabled").touch()
        self.assertEqual(gj.run(self.judge)["event"], "disabled")
        self.assertEqual(self.sessions(), 0)


class Session(unittest.TestCase):
    def test_command_is_pinned_read_only_and_has_no_shell(self):
        judge = gj.Judge(root=Path("/nonexistent/root"))
        command = judge.command(Path("/tmp/jd/work"), Path("/tmp/jd/mcp.json"))
        value = lambda flag: command[command.index(flag) + 1]
        self.assertEqual((value("--model"), value("--effort"), value("--max-turns")), (MODEL, "medium", "60"))
        self.assertEqual(gj.JUDGE["timeout_seconds"], 1800)
        self.assertNotIn("--fallback-model", command)
        self.assertEqual(value("--tools"), "Read,Grep,Glob")
        allowed = value("--allowedTools").split(",")
        self.assertFalse(any(a.startswith(("Bash", "Edit", "Write")) or a in {"Read", "Grep", "Glob"} for a in allowed))
        mcp_tools = {a.rsplit("__", 1)[-1] for a in allowed if a.startswith("mcp__")}
        self.assertEqual(mcp_tools, set(gj.READ_TOOLS))
        self.assertFalse(mcp_tools & {"capture_input", "record_decision", "correct_record", "capture_task",
                                      "execute_operation", "withdraw_record"})
        self.assertIn("--strict-mcp-config", command)
        with mock.patch.dict(os.environ, {gj.DSN_ENV: "host=/tmp/example-socket dbname=example"}):
            server = judge.mcp_config()["mcpServers"][gj.SERVER]
        self.assertNotIn("--write", server["args"])
        self.assertEqual(server["args"][-1], "serve")
        self.assertTrue(server["args"][1].endswith("profiles/reader"))

    def test_precedent_is_scoped_to_the_core_domain(self):
        command = gj.Judge(root=Path("/nonexistent/root")).command(Path("/tmp/jd/work"), Path("/tmp/jd/mcp.json"))
        prompt = command[command.index("-p") + 1]
        self.assertIn(f'domain="{gj.CORE_DOMAIN}"', prompt)
        self.assertIn("out of scope", prompt)
        self.assertNotIn("{core}", prompt)

    def test_environment_carries_no_credentials(self):
        inherited = {"HOME": "/Users/example", "GH_TOKEN": "t", "GITHUB_TOKEN": "t", "SSH_AUTH_SOCK": "/s",
                     "ANTHROPIC_API_KEY": "k", gj.DSN_ENV: "dsn", "GIZMO_LOCAL_ROOT": "/x", "CLAUDECODE": "1"}
        with mock.patch.dict(os.environ, inherited, clear=True):
            env = gj.session_env()
        self.assertEqual(set(env), {"HOME", "PATH", "MAX_MCP_OUTPUT_TOKENS"})


class Agreement(unittest.TestCase):
    def test_agreement_coverage_and_disagreements_by_source(self):
        predictions = [
            {"question": "pr-1", "source": "pr", "subject": 1, "verdict": "decide", "answer": "merge"},
            {"question": "pr-2", "source": "pr", "subject": 2, "verdict": "decide", "answer": "merge"},
            {"question": "pr-3", "source": "pr", "subject": 3, "verdict": "hold", "answer": None},
            {"question": "pr-4", "source": "pr", "subject": 4, "verdict": "decide", "answer": "close"},
            {"question": "problem-a-x", "source": "problem", "subject": "a", "verdict": "decide", "answer": "expected"},
            {"question": "problem-b-x", "source": "problem", "subject": "b", "verdict": "ask", "answer": None},
        ]
        pulls = [{"number": 1, "state": "MERGED"}, {"number": 2, "state": "CLOSED"}, {"number": 3, "state": "MERGED"},
                 {"number": 4, "state": "OPEN"}]
        triage = {"problems": {"a": {"status": "expected"}, "b": {"status": "open"}}}
        report = gj.agreement(predictions, gj.actual_answers(predictions, pulls, triage))
        self.assertEqual({k: report["pr"][k] for k in ("predictions", "decided", "held", "coverage", "resolved_decisions",
                                                       "agreed", "agreement", "holds_resolved", "unresolved")},
                         {"predictions": 4, "decided": 3, "held": 1, "coverage": 0.75, "resolved_decisions": 2,
                          "agreed": 1, "agreement": 0.5, "holds_resolved": 1, "unresolved": 1})
        self.assertEqual(report["pr"]["disagreements"], [{"question": "pr-2", "predicted": "merge", "actual": "close"}])
        self.assertEqual((report["problem"]["agreement"], report["problem"]["asked"]), (1.0, 1))
        self.assertIn("agreement 0.5", gj.as_text(report))

    def test_triage_is_scored_by_the_owners_marks_and_by_deployed_fixes(self):
        predictions = [
            {"question": "triage-a", "source": "triage", "subject": "a", "verdict": "decide", "answer": "fix"},
            {"question": "triage-b", "source": "triage", "subject": "b", "verdict": "decide", "answer": "fix"},
            {"question": "triage-c", "source": "triage", "subject": "c", "verdict": "hold", "answer": None},
            {"question": "triage-d", "source": "triage", "subject": "d", "verdict": "decide", "answer": "expected"},
        ]
        triage = {"problems": {"a": {"status": "fixed"}, "b": {"status": "expected"}, "c": {"status": "wontfix"},
                               "d": {"status": "open"}}}
        actual = gj.actual_answers(predictions, [], triage)
        self.assertEqual(actual, {"triage-a": "fix", "triage-b": "expected", "triage-c": "wontfix", "triage-d": None})
        report = gj.agreement(predictions, actual)["triage"]
        self.assertEqual((report["resolved_decisions"], report["agreed"], report["holds_resolved"], report["unresolved"]),
                         (2, 1, 1, 1))


if __name__ == "__main__":
    unittest.main()
