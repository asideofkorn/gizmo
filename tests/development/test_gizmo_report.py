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


def at(day, hour, minute=0):
    """A fictional local moment on 2026-12-<day>, so local days hold in any time zone."""
    return datetime(2026, 12, day, hour, minute).astimezone().isoformat()


def pull(number, created, merged=None, sha=None, labels=(), state=None):
    return {"number": number, "createdAt": created, "mergedAt": merged, "state": state or ("MERGED" if merged else "OPEN"),
            "mergeCommit": {"oid": sha + "0" * 33} if sha else None, "labels": [{"name": l} for l in labels],
            "author": {"login": "example-owner"}}


class FlowTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "deploy").mkdir()
        (self.root / "review").mkdir()
        events = [
            {"event": "deployed", "release": "gizmo-0000000", "time": "2026-11-20T20:00:00+00:00"},  # before the window
            {"event": "deployed", "release": "gizmo-aaaaaaa", "time": at(2, 19)},
            {"event": "skipped_no_runtime_change", "commit": "bbbbbbb" + "0" * 33, "time": at(2, 21)},
            {"event": "deployed", "release": "gizmo-ccccccc", "time": at(3, 18)},
            {"event": "rolled_back", "release": "gizmo-ccccccc", "to": "gizmo-aaaaaaa", "reason": "new error", "time": at(3, 18, 30)},
            {"event": "deployed", "release": "gizmo-ddddddd", "time": at(4, 20)},
            {"event": "dry_run", "commit": "x", "time": at(4, 20)},
        ]
        (self.root / "deploy" / "deploy-log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        reviews = [
            {"event": "reviewed", "pr": 2, "verdict": "pass", "time": at(2, 20)},
            {"event": "reviewed", "pr": 3, "verdict": "fail", "time": at(2, 20, 30)},
            {"event": "reviewed", "pr": 3, "verdict": "pass", "time": at(3, 17)},
            {"event": "review_failed", "pr": 4, "time": at(3, 17)},
            {"event": "held_for_owner", "pr": 2, "paths": ["ops/install.sh"], "time": at(2, 20)},
        ]
        (self.root / "review" / "review-log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in reviews))
        self.pulls = [
            pull(1, at(2, 17), at(2, 18), "aaaaaaa"),                              # deployed by the first deploy
            pull(2, at(2, 19), at(2, 20, 30), "bbbbbbb", labels=("agent-ready",)), # no runtime change; gate held it
            pull(5, at(3, 17), at(3, 17, 30), "eeeeeee", labels=("agent-ready",)), # shipped with the next deploy
            pull(3, at(2, 19, 30), at(3, 17, 45), "ccccccc", labels=("agent-ready",)),
            pull(6, at(4, 21), at(4, 22), "fffffff"),                              # merged, not yet deployed
            pull(7, at(4, 17)),                                                    # open, unlabelled
        ]
        self.now = datetime.fromisoformat(at(4, 23))

    def flow(self, pulls="default"):
        return gizmo_report.flow(self.root, "2026-12-01", "2026-12-04", self.pulls if pulls == "default" else pulls, now=self.now)

    def test_deploys_rollbacks_and_time_to_restore(self):
        f = self.flow()
        self.assertEqual(f["deploys"]["total"], 3)
        self.assertEqual(f["deploys"]["per_day"], 0.75)
        self.assertEqual(f["change_failure"], {"rollbacks": 1, "rate": 0.333, "time_to_restore_hours": 0.5})

    def test_lead_time_follows_each_pr_to_the_deploy_that_shipped_it(self):
        lead = self.flow()["lead_time"]
        self.assertEqual((lead["merged_prs"], lead["deployed_prs"], lead["no_runtime_change_prs"], lead["not_yet_deployed_prs"]),
                         (5, 3, 1, 1))
        # Deployed: #1 merged 18:00 deployed 19:00 (1 h); #5 and #3 deployed day 3 18:00 (0.5 h and 0.25 h).
        self.assertEqual(lead["merged_to_deployed_hours"], 0.5)
        self.assertEqual(lead["opened_to_deployed_hours"], 2.0)

    def test_review_pass_rate_and_wait(self):
        review = self.flow()["review"]
        self.assertEqual((review["verdicts"], review["passed"], review["pass_rate"], review["no_verdict"]), (3, 2, 0.667, 1))
        self.assertEqual(review["wait_hours"], 1.0)  # #2: 1 h to its verdict, #3: 1 h to its first verdict

    def test_owner_wait_counts_unlabelled_and_held_prs(self):
        owner = self.flow()["owner_wait"]
        self.assertEqual((owner["merged_prs"], owner["open_prs_waiting"], owner["oldest_open_hours"]), (3, 1, 6.0))
        self.assertEqual(owner["opened_to_merged_hours"], 1.0)  # #1 1 h, #2 1.5 h, #6 1 h

    def test_without_github_the_local_metrics_still_report(self):
        f = self.flow(pulls=None)
        self.assertEqual((f["github"], f["lead_time"], f["owner_wait"]), ("not read", None, None))
        self.assertEqual(f["deploys"]["total"], 3)
        self.assertIn("wasn't read", "\n".join(gizmo_report.flow_text(f)))

    def test_problem_first_seen_to_fix_deployed(self):
        import gizmo_problems
        telemetry = self.root / "runtime" / "profiles" / "operator" / "telemetry"
        telemetry.mkdir(parents=True)
        rows = [{"ts": at(1, 18), "tool": "capture_input", "error_category": "ValueError", "message": "Empty note"},
                {"ts": at(2, 18), "tool": "capture_input", "error_category": "ValueError", "message": "Empty note"}]
        (telemetry / "problems-2026-12.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        sig = gizmo_problems.signature(rows[0])
        gizmo_problems.mark(sig, "fixed", "deployed ddddddd", root=self.root, now=datetime.fromisoformat(at(3, 18)))
        self.assertEqual(self.flow()["problem_to_fix"], {"fixed": 1, "first_seen_to_fix_deployed_hours": 48.0})

    def test_report_and_text_carry_the_flow_section(self):
        data = gizmo_report.report(self.root, days=7, today=date(2026, 12, 4), pulls=self.pulls)
        self.assertEqual(data["flow"]["deploys"]["total"], 3)
        text = gizmo_report.as_text(data)
        self.assertIn("## Flow", text)
        self.assertIn("Lead time for 5 merged PRs", text)


if __name__ == "__main__":
    unittest.main()
