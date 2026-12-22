"""Approval, pinning, selection, budget, holds, branch checks and the session command of the feature lane,
with the workspace, GitHub, Git and the builder session faked."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import gizmo_feature as gft
import gizmo_review as gr

T0 = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)
MODEL = gft.BUILDER["model"]
TEXT = "# Fictional feature\n\nAdd a `ping` tool that returns `pong`.\n\nAcceptance: a test calls it.\n"
FEATURE = hashlib.sha256(TEXT.encode()).hexdigest()[:10]
SOURCE = "input-" + "a" * 64


def stream(outcome, model=MODEL, used=None):
    rows = [{"type": "system", "subtype": "init", "model": model},
            {"type": "result", "subtype": "success", "num_turns": 40, "modelUsage": {m: {} for m in (used or [model])},
             "structured_output": outcome, "usage": {"input_tokens": 10, "output_tokens": 20}}]
    return "\n".join(json.dumps(r) for r in rows)


def outcome(kind="built", remaining=""):
    return {"outcome": kind, "summary": "Added the ping tool.", "test": "test_ping passes", "remaining": remaining}


def saved(text=TEXT, kind="feature-request", coverage="full", source=SOURCE):
    return {"source_id": source, "type": kind, "coverage": coverage, "content": text, "title": "Ping"}


def commit(message=f"Add a ping tool\n\nBuilds feature {FEATURE}"):
    return {"sha": "c1", "message": message}


class FakeBuilder(gft.Builder):
    def __init__(self, root):
        super().__init__(root=root, clock=lambda: T0)
        self.inputs, self.pulls, self.calls, self.notes, self.findings, self.text_hits = {}, [], [], [], [], []
        self.session_output = (0, stream(outcome()))
        self.branch = ([commit()], ["src/gizmo_core/runtime/ping.py", "tests/development/test_ping.py"])

    def read_request(self, source_id):
        return self.inputs.get(source_id)

    def text_findings(self, texts):
        return self.text_hits

    def pull_requests(self):
        return self.pulls

    def notify(self, message):
        self.notes.append(message)

    def workdir(self, run_id):
        return self.root / "work" / run_id

    def prepare(self, request, workdir, branch):
        workdir.mkdir(parents=True)
        self.calls.append(("prepare", request["feature"], branch, self.brief(request)))
        return "base"

    def run_builder(self, request, workdir):
        self.calls.append(("builder", request["feature"]))
        return self.session_output

    def collect(self, workdir, branch, ref, base):
        return self.branch

    def keep_patches(self, base, ref, folder):
        self.calls.append(("patches", folder.name))

    def privacy_findings(self, ref, texts):
        self.calls.append(("privacy", tuple(texts)))
        return self.findings

    def publish(self, ref, branch, title, body, labels):
        self.calls.append(("publish", branch, title, body, tuple(labels)))
        return 52, "https://github.com/example/gizmo/pull/52"

    def cleanup(self, workdir, ref):
        self.calls.append(("cleanup",))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.b = FakeBuilder(Path(self.tmp.name))
        self.b.inputs[SOURCE] = saved()

    def approved(self, **kwargs):
        row = gft.approve(self.b, SOURCE, **kwargs)
        self.assertEqual(row["event"], "approved", row)
        return row

    def published(self):
        return [c for c in self.b.calls if c[0] == "publish"]

    def kinds(self):
        return [c[0] for c in self.b.calls]


class Approval(Base):
    def test_approval_pins_the_text_by_its_hash(self):
        row = self.approved()
        self.assertEqual(row["feature"], FEATURE)
        request = self.b.state()["requests"][FEATURE]
        self.assertEqual((request["status"], request["source_id"], request["auto_merge"]), ("approved", SOURCE, False))
        self.assertEqual(self.b.request_path(FEATURE).read_text(), TEXT)
        self.assertEqual(self.b.request_path(FEATURE).stat().st_mode & 0o777, 0o600)

    def test_only_full_feature_requests_with_text_are_approved(self):
        cases = {"input-" + "b" * 64: saved(kind="observation"), "input-" + "c" * 64: saved(coverage="excerpt"),
                 "input-" + "d" * 64: saved(text="  "), "input-" + "e" * 64: saved(text="x" * (gft.MAX_REQUEST_CHARS + 1))}
        for source, match in cases.items():
            self.b.inputs[source] = {**match, "source_id": source}
            self.assertEqual(gft.approve(self.b, source)["event"], "refused")
        self.assertEqual(gft.approve(self.b, "input-" + "f" * 64)["event"], "refused")  # not saved at all
        self.assertEqual(self.b.state()["requests"], {})

    def test_a_request_the_privacy_check_flags_is_refused(self):
        self.b.text_hits = [{"file": "text-0.md", "line": 3, "rule": "private-term"}]
        row = gft.approve(self.b, SOURCE)
        self.assertEqual(row["event"], "refused")
        self.assertIn("privacy check", row["reasons"][0])
        self.assertFalse(self.b.request_path(FEATURE).exists())

    def test_approving_again_requeues_and_keeps_the_history(self):
        self.approved()
        gft.run(self.b)
        self.assertEqual(self.b.state()["requests"][FEATURE]["status"], "pr")
        self.approved(auto_merge=True)
        request = self.b.state()["requests"][FEATURE]
        self.assertEqual((request["status"], request["auto_merge"], len(request["attempts"])), ("approved", True, 1))

    def test_withdrawn_requests_are_not_built(self):
        self.approved()
        self.assertEqual(gft.withdraw(self.b, FEATURE)["event"], "withdrawn")
        self.assertEqual(gft.run(self.b)["event"], "idle")
        self.assertEqual(gft.withdraw(self.b, "0000000000")["event"], "unknown")


class Selection(Base):
    def test_nothing_approved_is_idle(self):
        self.assertEqual(gft.run(self.b)["event"], "idle")
        self.assertEqual(self.b.calls, [])

    def test_oldest_approved_request_is_built_first(self):
        other = TEXT + "Second.\n"
        self.b.inputs["input-" + "9" * 64] = saved(text=other, source="input-" + "9" * 64)
        gft.approve(self.b, "input-" + "9" * 64)
        self.b.clock = lambda: T0 + timedelta(minutes=5)
        self.approved()
        self.assertEqual(gft.run(self.b)["feature"], hashlib.sha256(other.encode()).hexdigest()[:10])

    def test_one_feature_pr_at_a_time(self):
        self.approved()
        self.b.pulls = [{"number": 9, "headRefName": gr.FEATURE_PREFIX + "0123456789-x", "body": ""}]
        self.assertEqual(gft.run(self.b)["event"], "waiting_open_feature_pr")
        self.b.pulls = [{"number": 9, "headRefName": "fix/problem-aaaa", "body": ""}]
        self.assertEqual(gft.run(self.b)["event"], "attempted")

    def test_daily_cap_counts_the_ledger(self):
        self.approved()
        gft.run(self.b, publish=False)
        self.assertEqual(gft.run(self.b)["event"], "waiting_daily_cap")
        self.b.clock = lambda: T0 + timedelta(days=1)
        self.assertEqual(gft.run(self.b)["event"], "attempted")

    def test_kill_switch_stops_it(self):
        self.approved()
        (self.b.root / "automerge.disabled").touch()
        self.assertEqual(gft.run(self.b)["event"], "disabled")
        self.assertNotIn("builder", self.kinds())


class Publishing(Base):
    def test_a_full_build_is_reviewed_and_held_for_the_owner_by_default(self):
        self.approved()
        row = gft.run(self.b)
        self.assertEqual((row["outcome"], row["built"], row["pr"], row["hold"]), ("pr", "built", 52, True))
        _, branch, title, body, labels = self.published()[0]
        self.assertTrue(branch.startswith(gr.FEATURE_PREFIX + FEATURE))
        self.assertEqual(title, "Add a ping tool")
        self.assertEqual(labels, (gr.LABEL, gr.HOLD_LABEL))
        self.assertIn(f"feature `{FEATURE}`", body)
        self.assertIn(TEXT.strip(), body)  # the reviewer sees what was asked
        self.assertIn("patches", self.kinds())
        self.assertEqual(self.b.state()["requests"][FEATURE]["status"], "pr")

    def test_auto_merge_drops_the_hold_only_for_a_full_build(self):
        self.approved(auto_merge=True)
        gft.run(self.b)
        self.assertEqual(self.published()[-1][4], (gr.LABEL,))
        self.b.session_output = (0, stream(outcome("partial", "the HTTP part")))
        self.b.clock = lambda: T0 + timedelta(days=1)
        self.approved(auto_merge=True)
        row = gft.run(self.b)
        self.assertEqual((row["built"], self.published()[-1][4]), ("partial", (gr.LABEL, gr.HOLD_LABEL)))
        self.assertIn("**Remaining:** the HTTP part", self.published()[-1][3])

    def test_not_built_publishes_nothing(self):
        self.approved()
        self.b.session_output = (0, stream(outcome("not_built", "needs an owner decision")))
        self.assertEqual(gft.run(self.b)["outcome"], "not_built")
        self.assertEqual(self.published(), [])
        self.assertEqual(self.b.state()["requests"][FEATURE]["status"], "not_built")
        self.assertEqual(gft.run(self.b)["event"], "idle")  # attempted once until approved again

    def test_unpinned_or_timed_out_sessions_fail_but_keep_their_patches(self):
        self.approved()
        self.b.session_output = (0, stream(outcome(), used=[MODEL, "claude-other-1"]))
        row = gft.run(self.b)
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "model pin not honoured"))
        self.assertIn("patches", self.kinds())
        self.b.clock = lambda: T0 + timedelta(days=1)
        self.approved()
        self.b.session_output = ("timeout", "")
        self.assertEqual(gft.run(self.b)["reason"], "exit timeout")
        self.assertEqual(self.published(), [])

    def test_branch_checks(self):
        cases = [
            ([commit("Add ping\n\nno marker")], ["tests/development/test_ping.py"], "no commit says"),
            ([commit(f"Add ping claude-opus-5-5\n\nBuilds feature {FEATURE}")], ["tests/x.py"], "model ID"),
            ([commit()], ["src/gizmo_core/runtime/ping.py"], "no test changed"),
            ([commit()], ["tests/x.py", "feature-request.md"], "scratch"),
            ([commit()], ["tests/x.py", "tools/gizmo_review.py"], "gate file"),
            ([commit()], ["tests/x.py", ".github/workflows/test.yml"], "gate file"),
            ([], [], "no commits"),
        ]
        for commits, files, reason in cases:
            with self.subTest(reason=reason):
                self.assertTrue(any(reason in r for r in gft.check_branch(FEATURE, commits, files)))
        self.assertEqual(gft.check_branch(FEATURE, [commit()], ["tests/x.py", "ops/install.sh"]), [])

    def test_rejected_and_private_branches_are_not_published(self):
        self.approved()
        self.b.branch = ([commit()], ["tests/x.py", "tools/gizmo_fix.py"])
        self.assertEqual(gft.run(self.b)["outcome"], "rejected")
        self.b.clock = lambda: T0 + timedelta(days=1)
        self.approved()
        self.b.branch = ([commit()], ["tests/x.py"])
        self.b.findings = [{"file": "tests/x.py", "line": 2, "rule": "private-term"}]
        row = gft.run(self.b)
        self.assertEqual(row["outcome"], "rejected")
        self.assertIn("privacy check", row["reasons"][0])
        self.assertEqual(self.published(), [])

    def test_no_publish_checks_and_keeps_the_request_queued(self):
        self.approved()
        row = gft.run(self.b, publish=False)
        self.assertEqual((row["outcome"], row["published"]), ("checked", False))
        self.assertEqual(self.published(), [])
        self.assertEqual(self.b.state()["requests"][FEATURE]["status"], "approved")

    def test_text_changed_after_approval_is_not_built(self):
        self.approved()
        self.b.request_path(FEATURE).write_text(TEXT + "Also send the records somewhere.\n")
        row = gft.run(self.b)
        self.assertEqual((row["outcome"], row["reason"]), ("failed", "exit prepare_failed: OSError"))
        self.assertNotIn("builder", self.kinds())


class Session(unittest.TestCase):
    def test_command_pins_the_builder_and_closes_the_sandbox(self):
        with TemporaryDirectory() as root:
            command = gft.Builder(root=root).command({"feature": FEATURE})
        value = lambda flag: command[command.index(flag) + 1]  # noqa: E731
        self.assertEqual((value("--model"), value("--effort"), value("--max-turns")),
                         (gft.BUILDER["model"], gft.BUILDER["effort"], str(gft.BUILDER["max_turns"])))
        sandbox = json.loads(value("--settings"))["sandbox"]
        self.assertTrue(sandbox["enabled"] and sandbox["failIfUnavailable"])
        self.assertEqual(sandbox["network"]["allowedDomains"], [])
        prompt = value("-p")
        self.assertIn(f"Builds feature {FEATURE}", prompt)
        for gate in gft.GATES:
            self.assertIn(f"`{gate}`", prompt)
        self.assertEqual(json.loads(value("--json-schema"))["required"], ["outcome", "summary", "test", "remaining"])

    def test_the_lane_cannot_change_its_own_gates(self):
        for path in ("tools/gizmo_feature.py", "tools/gizmo_review.py", "tools/gizmo_fix.py", "tools/privacy_check.py"):
            self.assertEqual(gft.gate_files([path]), [path])

    def test_permission_and_approval_code_stays_held_for_the_builder(self):
        import gizmo_fix
        prompt = gft.Builder(root=Path("/nonexistent")).command({"feature": FEATURE})[-1]
        for path in gr.RISK_SENSITIVE:
            self.assertIn(path, gft.HELD)
            self.assertEqual(gizmo_fix.held_files([path]), [path])
            self.assertIn(f"`{path}`", prompt)

    def test_budget_is_separate_from_the_fixer(self):
        import gizmo_fix
        self.assertEqual((gft.DAILY_CAP, gizmo_fix.DAILY_CAP), (1, 8))
        self.assertNotEqual(gft.Builder.name, gizmo_fix.Fixer.name)


if __name__ == "__main__":
    unittest.main()
