"""Local call log, secret scrubbing and usage stats (Core 0.4.0)."""
import asyncio
import json
import os
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import gizmo_core
from unittest import mock

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import calllog
import gateway

GATEWAY = str((Path(gizmo_core.RUNTIME) / "gateway.py").resolve())

# Fake, credential-shaped values. None of these is a real secret.
SECRETS = [
    "sk-ant-api03-" + "Ab1" * 12,
    "sk-proj-" + "Zx9" * 10,
    "ghp_" + "a1B2c3D4e5" * 4,
    "github_pat_" + "11ABCDEFG0" * 3,
    "xoxb-1234567890-" + "abcdEFGH" * 3,
    "AKIA" + "ABCDEFGHIJKLMNOP",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0LXVzZXIifQ.c2lnbmF0dXJlLXZhbHVlLXRlc3Q",
    "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmU\n-----END OPENSSH PRIVATE KEY-----",
    "AIza" + "SyA1b2C3d4E5f6G7h8I9j0KLMNOPQRSTUVW",
    "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc",
    "glpat-" + "xYz12AbC34dEf56GhI78",
    "Authorization: Basic dXNlcjpwYXNzd29yZDEyMw==",
]
ASSIGNMENTS = [("GOG_KEYRING_PASSWORD=", "hunter2-correct-horse"), ("password: ", "Tr0ub4dor&3x"),
               ("api_key=", "plainvalue123456"), ("https://alice:", "s3cretpass@example.invalid/x"),
               ('{"password": "', 'hunter2hunter2"}'), ('"api_token": "', 'abcdef123456"'),
               ("passphrase=", "open-sesame-77")]


def workspace(root):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gizmo-workspace").write_text("test\n")
    subprocess.run(["git", "-C", str(root), "add", ".gizmo-workspace"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=Test", "-c", "user.email=t@example.invalid",
                    "commit", "-qm", "seed"], check=True)


def lines(root):
    found = []
    for path in sorted((root / ".git" / "gizmo-core").glob("calls-*.jsonl")):
        found += [json.loads(line) for line in path.read_text().splitlines()]
    return found


class ScrubTests(unittest.TestCase):
    def test_seeded_secrets_never_survive(self):
        rng = random.Random(4)
        words = ["return", "the", "drill", "task-" + "0" * 64, "input-" + "f" * 64, "stifado", "op-2026-11-30-7f3a"]
        for trial in range(200):
            secret = rng.choice(SECRETS)
            prefix, value = rng.choice(ASSIGNMENTS)
            text = " ".join(rng.sample(words, 4)) + f" {secret} " + f"{prefix}{value} " + rng.choice(words)
            payload = {"content": text, "nested": [{"note": text}], "token": "anything-at-all",
                       "authorization": "Bearer " + "q" * 30}
            cleaned = json.dumps(calllog.scrub(payload))
            for leaked in (secret, value, "anything-at-all", "q" * 30):
                self.assertNotIn(leaked, cleaned, trial)
            self.assertIn("[REDACTED]", cleaned)
            for kept in ("task-" + "0" * 64, "input-" + "f" * 64, "op-2026-11-30-7f3a"):
                if kept in text:
                    self.assertIn(kept, cleaned)

    def test_secret_key_names_are_masked(self):
        cleaned = calllog.scrub({"auth_token": "t-1", "credentials": "c-2", "passphrase": "p-3",
                                 "client_secret": "s-4", "title": "Spacer return"})
        self.assertEqual(cleaned, {"auth_token": "[REDACTED]", "credentials": "[REDACTED]",
                                   "passphrase": "[REDACTED]", "client_secret": "[REDACTED]",
                                   "title": "Spacer return"})

    def test_unterminated_private_keys_scrub_quickly(self):
        import time
        text = "-----BEGIN RSA PRIVATE KEY-----MIIEow" * 20000
        started = time.monotonic()
        cleaned = calllog.scrub_text(text)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertNotIn("MIIEow", cleaned)

    def test_ordinary_text_is_unchanged(self):
        text = "Return the unopened teal tile spacers to the store on Saturday; priority unknown."
        self.assertEqual(calllog.scrub({"content": text}), {"content": text})


class CallLogTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        workspace(self.root)
        env = mock.patch.dict(os.environ, {"GIZMO_RUN_ID": "run-test-1"})
        env.start()
        self.addCleanup(env.stop)

    def call(self, server, tool, args):
        return asyncio.run(server.call_tool(tool, args))[1]

    def test_reads_and_writes_are_logged_with_summaries(self):
        server = gateway.build_server(self.root, True, False)
        rev = self.call(server, "discover", {})["revision"]
        args = {"operation_id": "op-log-1", "title": "Spacer return", "input_type": "observation",
                "content": "Return the teal spacers. GOG_KEYRING_PASSWORD=hunter2-correct-horse",
                "coverage": "full", "author": "Test", "captured": "2026-11-30", "tags": ["errand"],
                "expected_revision": rev}
        saved = self.call(server, "capture_input", args)
        again = self.call(server, "capture_input", args)
        self.assertEqual(saved, again)
        self.call(server, "get_context", {"query": "teal spacers", "domain": "inputs"})
        self.call(server, "get_context", {"query": "lighthouse rollout", "domain": "all"})
        log = lines(self.root)
        self.assertNotIn("hunter2-correct-horse", json.dumps(log))
        calls = [line for line in log if line["event"] == "call"]
        self.assertEqual([c["tool"] for c in calls],
                         ["discover", "capture_input", "capture_input", "get_context", "get_context"])
        for line in log:
            for key in ("v", "ts", "event", "session", "workspace", "profile", "core_version", "run"):
                self.assertIn(key, line)
            self.assertEqual(line["run"], "run-test-1")
        first, retry, hit, miss = calls[1:]
        self.assertEqual(first["outcome"], "ok")
        self.assertFalse(first["replayed"])
        self.assertTrue(retry["replayed"])
        self.assertNotIn("record", first)
        self.assertNotIn("arguments", first)
        self.assertNotIn("Spacer return", json.dumps(log))
        self.assertIn(hit["status"], {"ok", "candidates"})
        self.assertGreaterEqual(hit["matches"], 1)
        self.assertNotIn("returned", hit)
        self.assertIn(miss["status"], {"no_match", "partial"})
        self.assertEqual(miss["matches"], 0)
        self.assertEqual(calls[0]["client"], "cli")

    def test_errors_are_logged_and_scrubbed(self):
        server = gateway.build_server(self.root, True, False)
        with self.assertRaises(Exception):
            asyncio.run(server.call_tool("capture_observation", {
                "operation_id": "op-bad", "domain": "trial", "subject": "x", "text": "api_key=plainvalue123456",
                "sources": [], "expected_revision": "0" * 40}))
        line = lines(self.root)[-1]
        self.assertEqual((line["tool"], line["outcome"]), ("capture_observation", "error"))
        self.assertTrue(line["error_category"])
        self.assertNotIn("plainvalue123456", json.dumps(line))

    def test_log_failure_never_fails_a_call(self):
        (self.root / ".git" / "gizmo-core").write_text("not a directory")
        server = gateway.build_server(self.root, False, False)
        self.assertIn("revision", self.call(server, "discover", {}))
        self.assertIn("revision", self.call(server, "discover", {}))

    def test_disabled_log_writes_nothing(self):
        with mock.patch.dict(os.environ, {"GIZMO_CALL_LOG": "off"}):
            server = gateway.build_server(self.root, False, False)
            self.call(server, "discover", {})
        self.assertFalse((self.root / ".git" / "gizmo-core").exists())

    def test_retention_keeps_three_months(self):
        folder = self.root / ".git" / "gizmo-core"
        folder.mkdir()
        for month in ("2026-07", "2026-08", "2026-09", "2026-10", "2026-11"):
            (folder / f"calls-{month}.jsonl").write_text("")
        calllog.prune(folder, today="2026-11-30")
        self.assertEqual(sorted(p.name for p in folder.glob("calls-*")),
                         ["calls-2026-08.jsonl", "calls-2026-09.jsonl", "calls-2026-10.jsonl", "calls-2026-11.jsonl"])

    def test_long_running_process_prunes_when_the_month_changes(self):
        folder = self.root / ".git" / "gizmo-core"
        folder.mkdir()
        for month in ("2026-07", "2026-08", "2026-09"):
            (folder / f"calls-{month}.jsonl").write_text("")
        clock = [calllog.datetime(2026, 11, 30, 12, tzinfo=calllog.timezone.utc)]
        log = calllog.CallLog(self.root, workspace="w", profile="read", core_version="t", clock=lambda: clock[0])
        log.write({"event": "call", "tool": "discover"})
        self.assertFalse((folder / "calls-2026-07.jsonl").exists())
        self.assertTrue((folder / "calls-2026-08.jsonl").exists())
        clock[0] = calllog.datetime(2027, 1, 2, 12, tzinfo=calllog.timezone.utc)
        log.write({"event": "call", "tool": "discover"})
        self.assertEqual(sorted(p.name for p in folder.glob("calls-*")),
                         ["calls-2026-11.jsonl", "calls-2027-01.jsonl"])

    def test_line_separators_in_content_round_trip(self):
        server = gateway.build_server(self.root, True, False)
        rev = self.call(server, "discover", {})["revision"]
        saved = self.call(server, "capture_input", {
            "operation_id": "op-sep-1", "title": "List", "input_type": "observation",
            "content": "Shopping\u2028" + "2\u2029eggs\u0085PRIVATE tail", "coverage": "full",
            "author": "Test", "captured": "2026-11-30", "tags": ["list"], "expected_revision": rev})
        self.assertTrue(all(isinstance(line, dict) for line in calllog.read_lines(self.root)))
        self.assertEqual(calllog.stats(list(calllog.read_lines(self.root)))["calls"], 2)
        calllog.forget(self.root, {saved["result"]["source_id"]})
        raw = "".join(p.read_text() for p in (self.root / ".git" / "gizmo-core").glob("calls-*.jsonl"))
        self.assertNotIn("PRIVATE tail", raw)
        self.assertNotIn("Shopping", raw)

    def test_forget_matches_whole_identifiers_only(self):
        folder = self.root / ".git" / "gizmo-core"
        folder.mkdir()
        rows = [{"event": "call", "ts": "2026-11-30T10:00:01Z", "record": "obs-1"},
                {"event": "call", "ts": "2026-11-30T10:00:01Z", "record": "obs-10"},
                {"event": "call", "ts": "2026-11-30T10:00:01Z", "returned": ["a", "obs-1"]},
                {"event": "call", "ts": "2026-11-30T10:00:01Z", "arguments": {"query": "obs-1 and more"}}]
        path = folder / "calls-2026-11.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        inode = path.stat().st_ino
        self.assertEqual(calllog.forget(self.root, {"obs-1"}), 2)
        self.assertEqual(calllog.forget(self.root, {"1"}), 0)
        kept = [json.loads(l) for l in path.read_text().splitlines()]
        self.assertEqual([r.get("record") for r in kept], ["obs-10", None])
        self.assertNotEqual(path.stat().st_ino, inode)
        self.assertEqual(sorted(p.name for p in folder.iterdir() if p.name.endswith(".tmp")), [])

    def test_tip_failure_never_fails_a_write(self):
        server = gateway.build_server(self.root, True, False)
        rev = self.call(server, "discover", {})["revision"]
        with mock.patch.object(gateway, "_tip", side_effect=OSError("no git")):
            saved = self.call(server, "capture_input", {
                "operation_id": "op-tip-1", "title": "Tip", "input_type": "observation", "content": "x",
                "coverage": "full", "author": "Test", "captured": "2026-11-30", "tags": ["t"],
                "expected_revision": rev})
        self.assertIn("source_id", saved["result"])
        self.assertNotIn("replayed", lines(self.root)[-1])

    def test_linked_worktree_shares_the_main_log(self):
        other = self.root.parent / (self.root.name + "-wt")
        subprocess.run(["git", "-C", str(self.root), "worktree", "add", "-q", "--detach", str(other)], check=True)
        self.addCleanup(subprocess.run, ["rm", "-rf", str(other)])
        self.assertEqual(calllog.folder_for(other), calllog.folder_for(self.root))
        with TemporaryDirectory() as plain:
            self.assertIsNone(calllog.folder_for(plain))
            log = calllog.CallLog(plain, workspace="w", profile="read", core_version="t")
            log.write({"event": "call"})
            self.assertFalse((Path(plain) / ".git").exists())

    def test_file_permissions_are_private(self):
        server = gateway.build_server(self.root, False, False)
        self.call(server, "discover", {})
        folder = self.root / ".git" / "gizmo-core"
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        for path in folder.glob("calls-*.jsonl"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_purge_removes_withdrawn_lines(self):
        server = gateway.build_server(self.root, True, False)
        rev = self.call(server, "discover", {})["revision"]
        saved = self.call(server, "capture_input", {
            "operation_id": "op-purge-1", "title": "Plum note", "input_type": "observation",
            "content": "The violet plum ledger stays private.", "coverage": "full", "author": "Test",
            "captured": "2026-11-30", "tags": ["note"], "expected_revision": rev})
        source = saved["result"]["source_id"]
        self.call(server, "get_context", {"query": source, "domain": "inputs"})
        self.call(server, "withdraw_input", {"operation_id": "op-purge-2", "source_id": source,
                                             "reason": "test", "expected_revision": saved["revision"]})
        self.assertNotIn("violet plum", json.dumps(lines(self.root)))
        # Historical content-bearing logs must still be purgeable after changing defaults.
        for _ in range(2):
            server.call_log.write({"event": "call", "tool": "capture_input", "record": source,
                                   "arguments": {"content": "violet plum", "source_id": source}})
        self.assertIn("violet plum", json.dumps(lines(self.root)))
        out = subprocess.run([sys.executable, GATEWAY, "--workspace", str(self.root), "purge-withdrawn", "--confirm"],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        report = json.loads(out.stdout)
        self.assertGreaterEqual(report["call_log_lines_removed"], 2)
        remaining = json.dumps(lines(self.root))
        self.assertNotIn("violet plum", remaining)
        self.assertNotIn(source, remaining)

    def test_stdio_attempt_identity_is_recorded_without_client_content(self):
        async def run():
            params = StdioServerParameters(command=sys.executable,
                                           args=[GATEWAY, "--workspace", str(self.root), "serve"])
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                await session.call_tool("discover", {})
                for _ in range(100):
                    if list(calllog.read_lines(self.root)): break
                    await asyncio.sleep(.01)
        asyncio.run(run())
        call = [line for line in calllog.read_lines(self.root) if line["event"] == "call"][-1]
        self.assertIsNone(call["client"])
        self.assertTrue(call["request_id"])
        self.assertTrue(call["session"])
        self.assertEqual(call["measurement_boundary"], "sdk_dispatch_to_ready")


FIXTURE = [
    {"v": 1, "event": "start", "session": "s1", "client": "claude-code", "run": None},
    {"v": 1, "event": "call", "session": "s1", "client": "claude-code", "client_version": "2.1", "tool": "discover",
     "outcome": "ok", "duration_ms": 4.0, "domains_routed": ["tasks"], "unsupported": False, "ts": "2026-11-30T10:00:00Z"},
    {"v": 1, "event": "call", "session": "s1", "client": "claude-code", "client_version": "2.1", "tool": "get_context",
     "outcome": "ok", "duration_ms": 10.0, "domain": "tasks", "status": "ok", "matches": 2, "ts": "2026-11-30T10:00:01Z"},
    {"v": 1, "event": "call", "session": "s2", "client": "codex", "client_version": "0.171", "tool": "get_context",
     "outcome": "ok", "duration_ms": 20.0, "domain": "finances", "status": "no_match", "matches": 0,
     "ts": "2026-11-30T11:00:00Z", "run": "run-7"},
    {"v": 1, "event": "call", "session": "s2", "client": "codex", "client_version": "0.171", "tool": "discover",
     "outcome": "ok", "duration_ms": 30.0, "domains_routed": [], "unsupported": True, "domain_requested": "finances",
     "ts": "2026-11-30T11:00:01Z", "run": "run-7"},
    {"v": 1, "event": "call", "session": "s2", "client": "codex", "client_version": "0.171", "tool": "capture_task",
     "outcome": "error", "error_category": "ValueError", "duration_ms": 40.0, "ts": "2026-11-30T11:00:02Z", "run": "run-7"},
    {"v": 1, "event": "call", "session": "s2", "client": "codex", "client_version": "0.171", "tool": "capture_task",
     "outcome": "ok", "replayed": True, "duration_ms": 50.0, "ts": "2026-11-30T11:00:03Z", "run": "run-7"},
]


class StatsTests(unittest.TestCase):
    def test_golden_stats(self):
        stats = calllog.stats(FIXTURE)
        self.assertEqual(stats["calls"], 6)
        self.assertEqual(stats["sessions"], 2)
        self.assertEqual(stats["by_client"], {"claude-code": 2, "codex": 4})
        self.assertEqual(stats["by_tool"], {"capture_task": 2, "discover": 2, "get_context": 2})
        self.assertEqual(stats["errors"], {"ValueError": 1})
        self.assertEqual(stats["reads"]["by_status"], {"no_match": 1, "ok": 1})
        self.assertEqual(stats["reads"]["by_domain"]["finances"], {"no_match": 1})
        self.assertEqual(stats["unsupported_domains"], {"finances": 1})
        self.assertEqual(stats["writes"], {"total": 2, "replayed": 1, "refused": 1})
        self.assertEqual(stats["latency_ms"]["get_context"], {"median": 15.0, "p95": 20.0})
        run = calllog.stats(FIXTURE, run="run-7")
        self.assertEqual(run["calls"], 4)
        self.assertEqual([c["tool"] for c in run["sequence"]],
                         ["get_context", "discover", "capture_task", "capture_task"])

    def test_report_writes_markdown_and_json(self):
        with TemporaryDirectory() as out:
            paths = calllog.write_report(calllog.stats(FIXTURE), Path(out), stamp="2026-11-30")
            md, js = (Path(p) for p in paths)
            self.assertEqual(json.loads(js.read_text())["calls"], 6)
            text = md.read_text()
            for phrase in ("# Gizmo usage", "codex", "finances", "no_match"):
                self.assertIn(phrase, text)

    def test_stats_cli(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workspace(root)
            folder = root / ".git" / "gizmo-core"
            folder.mkdir(mode=0o700)
            (folder / "calls-2026-11.jsonl").write_text("".join(json.dumps(line) + "\n" for line in FIXTURE))
            out = subprocess.run([sys.executable, GATEWAY, "--workspace", str(root), "stats", "--since", "all"],
                                 capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)["calls"], 6)
            reports = root / "reports"
            out = subprocess.run([sys.executable, GATEWAY, "--workspace", str(root), "stats", "--since", "all",
                                  "--report", "--out", str(reports)], capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(len(list(reports.glob("gizmo-usage-*.md"))), 1)


if __name__ == "__main__":
    unittest.main()
