"""Rollups and the report over fictional telemetry, coordinator, ledger and backup files."""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import gizmo_report


def stamp(days_ago=0, hour=12):
    moment = datetime.now().astimezone().replace(hour=hour, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)
    return moment.astimezone(timezone.utc).isoformat()


class ReportTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.telemetry = self.root / "runtime" / "profiles" / "operator" / "telemetry"
        self.telemetry.mkdir(parents=True)
        rows = [{"ts": stamp(), "profile": "apply", "tool": "get_context", "outcome": "ok", "inclusive_ms": {"handler": ms},
                 "tool_result_bytes": 1000, "app": "claude-desktop", "core_build": "0.9.0.dev8+abc1234"} for ms in (100, 200, 900)]
        rows.append({"ts": stamp(), "profile": "apply", "tool": "capture_input", "outcome": "error", "error_category": "Conflict",
                     "inclusive_ms": {"handler": 50}, "app": "codex", "core_build": "0.9.0.dev8+abc1234"})
        (self.telemetry / "metrics.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        runs = self.root / "workers" / "runs"
        runs.mkdir(parents=True)
        (runs / "coordinator-log.jsonl").write_text(
            json.dumps({"started_at": stamp(), "status": "completed", "dispatches_this_run": 2, "wall_seconds": 60}) + "\n"
            + json.dumps({"time": stamp(), "status": "skipped_no_change"}) + "\n")
        run = self.root / "workers" / "ledger" / "dsp-1"
        run.mkdir(parents=True)
        (run / "dispatch.json").write_text(json.dumps({
            "started_at": stamp(), "role": "proposer", "status": "needs_receipt_verification", "wall_seconds": 40,
            "tokens": {"input_tokens": 10, "output_tokens": 500}, "cost_usd_list_estimate": 0.25, "model_pin_honoured": True}))
        (self.root / "backups").mkdir()
        (self.root / "backups" / "backup-log.jsonl").write_text(json.dumps({"time": stamp(), "status": "ok", "backup": "nightly-x"}) + "\n")

    def test_report_summarizes_calls_runs_workers_and_backups(self):
        data = gizmo_report.report(self.root, days=7)
        calls = data["gizmo_calls"]
        self.assertEqual((calls["total"], calls["errors"]), (4, 1))
        self.assertEqual(calls["apps"], {"claude-desktop": 3, "codex": 1})
        self.assertEqual(calls["core_builds"], {"0.9.0.dev8+abc1234": 4})
        context = next(t for t in calls["by_tool"] if t["tool"] == "get_context")
        self.assertEqual((context["calls"], context["typical_ms"], context["max_ms"]), (3, 200, 900))
        self.assertEqual(data["coordinator"]["runs"], {"completed": 1, "skipped_no_change": 1})
        self.assertEqual(data["workers"]["tokens"], {"input_tokens": 10, "output_tokens": 500})
        self.assertEqual(data["workers"]["cost_usd_list_estimate"], 0.25)
        self.assertEqual(data["backups"]["last"], "nightly-x")
        self.assertIn("Gizmo calls: 4 (1 errors)", gizmo_report.as_text(data))

    def test_rollup_keeps_old_days_and_never_shrinks_a_day(self):
        gizmo_report.rollup(self.root)
        daily = self.telemetry / gizmo_report.DAILY
        self.assertEqual(sum(json.loads(l)["calls"] for l in daily.read_text().splitlines()), 4)
        # Raw metrics rotate away; the daily summaries stay.
        (self.telemetry / "metrics.jsonl").write_text(json.dumps({"ts": stamp(), "profile": "apply", "tool": "get_context",
                                                                   "outcome": "ok", "inclusive_ms": {"handler": 5}}) + "\n")
        gizmo_report.rollup(self.root)
        rows = [json.loads(l) for l in daily.read_text().splitlines()]
        self.assertEqual(next(r for r in rows if r["tool"] == "get_context")["calls"], 3)

    def test_days_older_than_ninety_are_pruned(self):
        old = (date.today() - timedelta(days=gizmo_report.KEEP_DAYS + 5)).isoformat()
        (self.telemetry / gizmo_report.DAILY).write_text(json.dumps({"day": old, "profile": "apply", "tool": "x", "calls": 1}) + "\n")
        gizmo_report.rollup(self.root)
        self.assertNotIn(old, (self.telemetry / gizmo_report.DAILY).read_text())


if __name__ == "__main__":
    unittest.main()
