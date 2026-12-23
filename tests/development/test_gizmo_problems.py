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


TRACEBACK = """Traceback (most recent call last):
  File "/opt/example/venv/lib/python3.12/site-packages/gizmo_core/runtime/socket_server.py", line 120, in serve
    handle(connection)
  File "/opt/example/venv/lib/python3.12/site-packages/gizmo_core/runtime/core.py", line 88, in open_store
    raise ConnectionError(f"database unavailable after {tries} tries: 'fictional-dsn'")
ConnectionError: database unavailable after 3 tries: 'fictional-dsn'
"""


class SourceTests(unittest.TestCase):
    """Failures that never pass through a tool call, collected read-only from fictional operational logs."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = datetime.now(timezone.utc)

    def append(self, name, *lines):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as handle:
            handle.writelines((l if isinstance(l, str) else json.dumps(l)) + "\n" for l in lines)

    def when(self, hours_ago=1):
        return (self.now - timedelta(hours=hours_ago)).isoformat()

    def collect(self):
        return gizmo_problems.collect(self.root, now=self.now)

    def by_source(self):
        return {p["source"]: p for p in gizmo_problems.problems(self.root, days=7, gather=False)}

    def test_server_tracebacks_and_starts_that_never_listen(self):
        start = {"event": "start", "workspace": "w1", "profile": "apply", "mode": "serve-socket-parent"}
        child = {"event": "start", "workspace": "w1", "profile": "apply", "mode": "serve-socket"}
        self.append("runtime/mcp.log", start, {"event": "listening", "socket": "/tmp/x.sock"},
                    {"event": "start", "mode": "serve"}, child, child, "some warning line", TRACEBACK.rstrip("\n"), start, start)
        found = self.collect()
        self.assertEqual([(r["source"], r["error_category"]) for r in found],
                         [("server", "ConnectionError"), ("server", "start_failed")])
        crash = found[0]
        self.assertEqual(crash["frames"], ["socket_server.py:120 serve", "core.py:88 open_store"])
        self.assertNotIn("fictional-dsn", crash["message"])
        self.assertEqual(self.collect(), [])  # each line is read once
        self.append("runtime/mcp.log", start)  # the earlier pending start never listened either
        self.assertEqual([r["error_category"] for r in self.collect()], ["start_failed"])
        self.append("runtime/mcp.log", {"event": "listening", "socket": "/tmp/x.sock"})
        self.assertEqual(self.collect(), [])

    def test_truncated_log_is_read_again_from_the_start(self):
        log = self.root / "runtime" / "mcp.log"
        self.append("runtime/mcp.log", TRACEBACK.rstrip("\n"))
        self.assertEqual(len(self.collect()), 1)
        log.write_text("")  # truncated in place
        self.assertEqual(self.collect(), [])
        self.append("runtime/mcp.log", TRACEBACK.rstrip("\n"))
        self.assertEqual(len(self.collect()), 1)

    def test_partly_written_line_waits(self):
        path = self.root / "deploy" / "deploy-log.jsonl"
        path.parent.mkdir(parents=True)
        line = json.dumps({"event": "build_failed", "commit": "abc", "time": self.when()})
        path.write_text(line[:20])
        self.assertEqual(self.collect(), [])
        path.write_text(line + "\n")
        self.assertEqual([r["error_category"] for r in self.collect()], ["build_failed"])

    def test_deploy_review_backup_and_coordinator_failures(self):
        self.append("deploy/deploy-log.jsonl",
                    {"event": "deployed", "release": "gizmo-a", "time": self.when(9)},
                    {"event": "rolled_back", "release": "gizmo-b", "reason": "3 new kinds of failed call", "time": self.when(8)},
                    {"event": "rolled_back", "release": "gizmo-c", "reason": "5 new kinds of failed call", "time": self.when(7)},
                    {"event": "held", "commit": "d", "reason": "schema change", "time": self.when(6)},
                    {"event": "held", "commit": "e", "reason": "backup failed", "time": self.when(5)},
                    {"event": "smoke_failed", "commit": "f", "problems": ["x"], "time": self.when(4)})
        self.append("review/review-log.jsonl",
                    {"event": "reviewed", "pr": 3, "verdict": "fail", "time": self.when(3)},
                    {"event": "review_failed", "pr": 4, "exit_code": 1, "time": self.when(3)},
                    {"event": "merge_refused", "pr": 5, "detail": "GraphQL: Pull request is not mergeable", "time": self.when(2)},
                    {"event": "state_damaged", "detail": "unreadable: PermissionError", "new": True, "time": self.when(2)},
                    {"event": "state_damaged", "detail": "unreadable: PermissionError", "new": False, "time": self.when(2)},
                    {"event": "state_damaged", "detail": "unreadable: PermissionError", "new": False, "time": self.when(1)})
        self.append("backups/backup-log.jsonl", {"time": self.when(5), "status": "ok", "backup": "nightly-1"},
                    {"time": self.when(1), "status": "failed", "backup": "nightly-2", "detail": "records=12"})
        self.append("workers/runs/coordinator-log.jsonl", {"time": self.when(2), "status": "skipped_no_change"},
                    {"started_at": self.when(1), "status": "failed", "run_id": "coord-1"})
        found = self.collect()
        self.assertEqual(sorted((r["source"], r["error_category"]) for r in found), [
            ("backup", "backup_failed"), ("coordinator", "run_failed"), ("deploy", "held"),
            ("deploy", "rolled_back"), ("deploy", "rolled_back"), ("deploy", "smoke_failed"),
            ("review", "merge_refused"), ("review", "review_failed"), ("review", "state_damaged")])
        problems = gizmo_problems.problems(self.root, days=7, gather=False)
        rolled = [p for p in problems if p["error_category"] == "rolled_back"]
        self.assertEqual((len(rolled), rolled[0]["count"]), (1, 2))  # deduplicated by signature like calls
        self.assertNotIn("records", json.dumps(found))  # log detail is never copied
        self.assertNotIn("GraphQL", json.dumps(found))
        self.assertEqual(self.collect(), [])

    def test_failed_and_unpinned_dispatches_once_each(self):
        def dispatch(name, **fields):
            folder = self.root / "workers" / "ledger" / name
            folder.mkdir(parents=True)
            (folder / "dispatch.json").write_text(json.dumps({"role": "proposer", "started_at": self.when(), **fields}))
        dispatch("dsp-1", status="failed", exit_code=1, model_pin_honoured=True)
        dispatch("dsp-2", status="needs_receipt_verification", model_pin_honoured=False)
        dispatch("dsp-3", status="refused_daily_cap")
        dispatch("dsp-4", status="needs_receipt_verification", model_pin_honoured=True)
        dispatch("dsp-5", status="running")
        found = self.collect()
        self.assertEqual(sorted(r["error_category"] for r in found), ["dispatch_failed", "model_pin_violation"])
        self.assertEqual({r["tool"] for r in found}, {"worker:proposer"})
        self.assertEqual(self.collect(), [])
        (self.root / "workers" / "ledger" / "dsp-5" / "dispatch.json").write_text(
            json.dumps({"role": "reviewer", "started_at": self.when(), "status": "failed", "exit_code": 2}))
        self.assertEqual([r["tool"] for r in self.collect()], ["worker:reviewer"])

    def test_slow_call_regression_against_the_tools_own_baseline(self):
        today = self.now.astimezone().date()
        rows = []
        for back in range(8, 0, -1):
            day = (today - timedelta(days=back)).isoformat()
            rows += [{"day": day, "profile": "apply", "tool": "get_context", "calls": 40, "p95_ms": 300.0},
                     {"day": day, "profile": "apply", "tool": "discover", "calls": 40, "p95_ms": 100.0},
                     {"day": day, "profile": "apply", "tool": "list_tasks", "calls": 40, "p95_ms": 50.0}]
        rows += [{"day": today.isoformat(), "profile": "apply", "tool": "get_context", "calls": 12, "p95_ms": 1400.0},
                 {"day": today.isoformat(), "profile": "apply", "tool": "discover", "calls": 12, "p95_ms": 450.0},
                 {"day": today.isoformat(), "profile": "apply", "tool": "list_tasks", "calls": 2, "p95_ms": 5000.0}]
        self.append("runtime/profiles/operator/telemetry/metrics-daily.jsonl", *rows)
        found = self.collect()
        self.assertEqual([(r["tool"], r["error_category"], r["baseline_p95_ms"]) for r in found],
                         [("get_context", "slow_call", 300.0)])  # discover: 4.5x but under 500 ms; list_tasks: 2 calls
        self.assertEqual(self.collect(), [])
        self.assertEqual(self.by_source()["latency"]["tool"], "get_context")

    def test_collected_problems_list_mark_brief_and_report_with_their_source(self):
        self.append("backups/backup-log.jsonl", {"time": self.when(1), "status": "failed"})
        month = self.now.strftime("%Y-%m")
        telemetry = self.root / "runtime" / "profiles" / "operator" / "telemetry"
        telemetry.mkdir(parents=True)
        (telemetry / f"problems-{month}.jsonl").write_text(json.dumps(row("Supply at least one field.")) + "\n")
        found = gizmo_problems.problems(self.root, days=7)
        self.assertEqual(sorted(p["source"] for p in found), ["backup", "call"])
        backup = next(p for p in found if p["source"] == "backup")
        self.assertIn("from backup", gizmo_problems.brief(backup))
        self.assertIn("occurrences", gizmo_problems.brief(backup))
        gizmo_problems.mark(backup["signature"], "expected", "disk was full", root=self.root)
        self.assertEqual([p["source"] for p in gizmo_problems.problems(self.root, days=7)], ["call"])
        data = gizmo_report.report(self.root, days=7)
        self.assertEqual(data["problems"]["by_source"], {"call": 1})
        self.assertEqual(oct((self.root / "problems" / f"collected-{month}.jsonl").stat().st_mode & 0o777), "0o600")

    def test_failed_runs_say_how_they_failed_and_which_record_to_open(self):
        self.append("workers/runs/coordinator-log.jsonl",
                    {"started_at": self.when(4), "status": "failed", "run_id": "coord-a", "exit_code": None},
                    {"started_at": self.when(3), "status": "failed", "run_id": "coord-b", "exit_code": "timeout", "num_turns": 9},
                    {"started_at": self.when(2), "status": "failed", "run_id": "coord-c", "exit_code": 1, "num_turns": 3},
                    {"started_at": self.when(1), "status": "failed", "run_id": "coord-d", "exit_code": 0,
                     "model_pin_honoured": False, "note": "private detail that must not be copied"})
        found = self.collect()
        self.assertEqual([(r["message"], r["ref"]) for r in found], [
            ("coordinator run failed before a session ran", "coord-a"),
            ("coordinator run hit its time limit", "coord-b"),
            ("coordinator run session exited with an error", "coord-c"),
            ("coordinator run ran on a model other than its pin", "coord-d")])
        self.assertNotIn("private detail", json.dumps(found))
        problems = gizmo_problems.problems(self.root, days=7, gather=False)
        self.assertEqual(len(problems), 4)  # each way of failing is its own problem
        timed_out = next(p for p in problems if "time limit" in p["pattern"])
        self.assertIn("(record: coord-b)", gizmo_problems.brief(timed_out))

    def test_old_collected_months_are_pruned(self):
        folder = self.root / "problems"
        folder.mkdir()
        (folder / "collected-2020-01.jsonl").write_text("")
        self.collect()
        self.assertFalse((folder / "collected-2020-01.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
