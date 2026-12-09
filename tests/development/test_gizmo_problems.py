"""Grouping, triage state and fix briefs over fictional problem rows."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import gizmo_problems
import gizmo_report


def stamp(hours_ago=0):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def row(message, tool="correct_record", category="ValueError", hours_ago=1, **extra):
    return {"problem_schema": 1, "ts": stamp(hours_ago), "tool": tool, "outcome": "error", "error_category": category,
            "message": message, "frames": ["gateway.py:245 call", "core.py:1368 correct_record"],
            "core_build": "0.9.0.dev8+abc1234", "profile": "apply", "app": "claude-code", **extra}


class ProblemTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.telemetry = self.root / "runtime" / "profiles" / "operator" / "telemetry"
        self.telemetry.mkdir(parents=True)

    def write(self, *rows):
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        with open(self.telemetry / f"problems-{month}.jsonl", "a") as handle:
            handle.writelines(json.dumps(r) + "\n" for r in rows)

    def test_same_failure_with_different_ids_is_one_problem(self):
        self.write(row("Error executing tool correct_record: Unknown record 'record-a1b2c3d4' at revision 12"),
                   row("Error executing tool correct_record: Unknown record 'record-ffff0000' at revision 40"),
                   row("Unverified person ck-fictional-person", tool="execute_operation"))
        found = gizmo_problems.problems(self.root, days=7)
        self.assertEqual([p["count"] for p in found], [2, 1])
        self.assertEqual(found[0]["pattern"], "Unknown record '…' at revision <n>")
        self.assertEqual(found[0]["frames"], ["gateway.py:245 call > core.py:1368 correct_record"])
        self.assertEqual(len(found[0]["samples"]), 2)

    def test_marked_fixed_hides_until_it_happens_again(self):
        self.write(row("Supply at least one field to correct.", hours_ago=5))
        sig = gizmo_problems.problems(self.root)[0]["signature"]
        gizmo_problems.mark(sig, "fixed", "PR #1", root=self.root)
        self.assertEqual(gizmo_problems.problems(self.root), [])
        self.assertEqual(gizmo_problems.problems(self.root, include_closed=True)[0]["status"], "fixed")
        self.write(row("Supply at least one field to correct.", hours_ago=0))
        again = gizmo_problems.problems(self.root)
        self.assertEqual((again[0]["status"], again[0]["note"]), ("regressed", "PR #1"))
        self.assertEqual(oct((self.root / "problems" / "state.json").stat().st_mode & 0o777), "0o600")

    def test_unknown_signature_and_status_are_refused(self):
        with self.assertRaises(ValueError):
            gizmo_problems.mark("0000000000", "fixed", root=self.root)
        self.write(row("x"))
        sig = gizmo_problems.problems(self.root)[0]["signature"]
        with self.assertRaises(ValueError):
            gizmo_problems.mark(sig, "done", root=self.root)

    def test_brief_explains_the_kind_of_problem(self):
        self.write(row("1 validation error for capture_inputArguments tags Field required", tool="capture_input",
                       category="invalid_request", frames=[]))
        text = gizmo_problems.brief(gizmo_problems.problems(self.root)[0])
        self.assertIn("rejected the call's arguments", text)
        self.assertIn("synthetic_workspace", text)
        self.assertNotIn("Where it failed", text)

    def test_report_lists_open_problems(self):
        self.write(row("Supply at least one field to correct."))
        data = gizmo_report.report(self.root, days=7)
        self.assertEqual((data["problems"]["open"], data["problems"]["failed_calls"]), (1, 1))
        self.assertIn("## Problems: 1 open", gizmo_report.as_text(data))


if __name__ == "__main__":
    unittest.main()
