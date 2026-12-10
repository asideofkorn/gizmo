"""Problem selection, dedup, budget, pin check, held paths, kill switch and the session environment of the
fixer scheduler, with problems, GitHub, Git and the fixer session faked."""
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


class FakeFixer(gf.Fixer):
    def __init__(self, root):
        super().__init__(root=root, clock=lambda: T0)
        self.found, self.pulls, self.calls, self.notes = [problem()], [], [], []
        self.session_output = (0, stream(FIXED))
        self.branch = ([commit()], ["src/gizmo_core/runtime/core.py", "tests/development/test_capture.py"])
        self.findings = []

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

    def run_fixer(self, p, workdir):
        self.calls.append(("fixer", p["signature"]))
        return self.session_output

    def collect(self, workdir, branch, ref, base):
        return self.branch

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
        self.fixer.found = [conflict, problem("aaaa111111", 2)]
        row = gf.run(self.fixer)
        self.assertEqual(row["signature"], "aaaa111111")
        spiking = {**conflict, "count": gf.CONFLICT_SPIKE}
        picked, skipped = gf.select([spiking, problem("aaaa111111", 2)], {"attempts": {}}, [], T0)
        self.assertEqual(picked["signature"], "dddd444444")
        _, skipped = gf.select([conflict], {"attempts": {}}, [], T0)
        self.assertEqual(skipped, [{"signature": "dddd444444", "reason": "retryable_conflict"}])

    def test_regressed_problem_is_picked(self):
        self.fixer.found = [problem("a4", 2, "regressed")]
        self.assertEqual(gf.run(self.fixer)["signature"], "a4")

    def test_problem_with_an_open_pr_is_skipped_by_branch_or_body(self):
        self.fixer.found = [problem("aaaa111111", 9), problem("bbbb222222", 5), problem("cccc333333", 1)]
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
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        self.assertEqual(sandbox["network"]["allowedDomains"], [])
        self.assertEqual(sandbox["filesystem"]["denyRead"], ["~"])  # the whole home folder, named once
        prompt = value("-p")
        self.assertIn("Fixes problem aaaa111111", prompt)
        for form in ("`.venv/bin/python ...`", "`git add <paths>`", "`git commit -m"):
            self.assertIn(form, prompt)


if __name__ == "__main__":
    unittest.main()
