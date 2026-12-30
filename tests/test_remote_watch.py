"""serve-http audit lines and gizmo-core-watch alerts, on a fictional workspace with fictional tokens."""

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import http.server
import io
import json
import os
import random
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

import httpx
import jwt

import gizmo_core
import test_remote_gateway as fixtures
from test_tool_annotations import capture_args, core_fixture


remote = gizmo_core.load("remote_gateway")
watch = gizmo_core.load("remote_watch")

PHRASE = "Fictional harbor survey notes"
OUTSIDE = "198.51.100.20"  # documentation addresses only
INSIDE = "192.0.2.30"


class AuditCase(unittest.IsolatedAsyncioTestCase):
    """A served app in signature mode that also writes an audit file and trusts X-Forwarded-For."""

    def setUp(self):
        self.root, _ = core_fixture(self)
        self.keys = fixtures.FakeKeyServer()
        self.audit_path = self.root.parent / "audit" / "audit.jsonl"
        self.audit_path.parent.mkdir()
        self.audit_now = datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc)
        self.build()

    def build(self, **changes):
        options = dict(verifier=self.keys.verifier(), servers=remote.build_servers(self.root),
                       audit=remote.AuditFile(self.audit_path, clock=lambda: self.audit_now),
                       proxy_header="X-Forwarded-For")
        options.update(changes)
        self.app = remote.build_app(self.root, resource_url=fixtures.RESOURCE, issuer=fixtures.ISSUER, **options)

    @contextlib.asynccontextmanager
    async def serving(self, client=("127.0.0.1", 50000)):
        async with self.app.router.lifespan_context(self.app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, client=client), base_url="http://127.0.0.1:8231") as http:
            self.http = http
            yield

    async def rpc(self, method="tools/list", params=None, token=None, headers=None):
        sent = {"accept": "application/json, text/event-stream", "content-type": "application/json", **(headers or {})}
        if token is not None:
            sent["authorization"] = f"Bearer {token}"
        message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        return await self.http.post("/mcp", headers=sent, content=json.dumps(message).encode())

    def lines(self, event=None):
        found = [json.loads(line) for line in self.audit_path.read_text().splitlines()]
        return [line for line in found if event is None or line["event"] == event]


class AuditLineTests(AuditCase):
    async def test_rejections_name_their_reason(self):
        now = int(fixtures.time.time())
        tokens = {
            "missing_token": None,
            "malformed": "fixture-opaque-token",
            "bad_algorithm": fixtures.hmac_with_public_key(fixtures.okta_claims()),
            "unknown_key": fixtures.signed(fixtures.okta_claims(), key=fixtures.OTHER_KEY, kid="fixture-unknown"),
            "bad_signature": fixtures.signed(fixtures.okta_claims(), key=fixtures.OTHER_KEY),
            "expired": fixtures.signed(fixtures.okta_claims(exp=now - 120)),
            "not_yet_valid": fixtures.signed(fixtures.okta_claims(nbf=now + 600)),
            "wrong_issuer": fixtures.signed(fixtures.okta_claims(iss="https://other-auth.example")),
            "wrong_audience": fixtures.signed(fixtures.okta_claims(aud="https://other.example/mcp")),
            "wrong_subject": fixtures.signed(fixtures.okta_claims(sub="fixture-someone-else")),
            "wrong_client": fixtures.signed(fixtures.okta_claims(cid="fixture-unknown-client")),
            "missing_scope": fixtures.signed(fixtures.okta_claims(scp=["profile"])),
        }
        async with self.serving():
            for reason, token in tokens.items():
                response = await self.rpc(token=token)
                self.assertIn(response.status_code, (401, 403), reason)
            self.assertEqual((await self.rpc(token=fixtures.signed(fixtures.okta_claims()))).status_code, 200)
        requests = self.lines("remote_request")
        self.assertEqual([line.get("reason") for line in requests], [*tokens, None])
        self.assertLessEqual(set(tokens), set(remote.REJECTION_REASONS))

    async def test_introspection_rejections_name_their_reason(self):
        auth = fixtures.FakeAuthorizationServer()
        self.build(verifier=auth.verifier())
        async with self.serving():
            for token in ("fixture-inactive-token", "fixture-subject-token", "fixture-client-token",
                          "fixture-expired-token", "fixture-audience-token", "fixture-issuer-token"):
                await self.rpc(token=token)
        self.assertEqual([line["reason"] for line in self.lines("remote_request")],
                         ["inactive", "wrong_subject", "wrong_client", "expired", "wrong_audience", "wrong_issuer"])

    async def test_caller_address_only_from_the_named_header_on_a_local_connection(self):
        token = fixtures.signed(fixtures.okta_claims())
        async with self.serving():
            await self.rpc(token=token, headers={"x-forwarded-for": f"{INSIDE}, {OUTSIDE}"})
            await self.rpc(token=token, headers={"x-real-ip": OUTSIDE})
            await self.rpc(token=token, headers={"x-forwarded-for": "fixture-not-an-address"})
        self.build()
        async with self.serving(client=("192.0.2.99", 50000)):
            await self.rpc(token=token, headers={"x-forwarded-for": OUTSIDE})
        self.build(proxy_header=None)
        async with self.serving():
            await self.rpc(token=token, headers={"x-forwarded-for": OUTSIDE})
        self.assertEqual([line.get("remote_addr") for line in self.lines("remote_request")],
                         [OUTSIDE, None, None, None, None])
        for name in ("Authorization", "cookie", "X Forwarded"):
            self.assertRaises(ValueError, remote.check_proxy_header, name)

    async def test_other_paths_are_counted_and_capped_without_the_path(self):
        self.build(other_log=remote.RateLimiter(limit=2))
        async with self.serving():
            for n in range(5):
                await self.http.get(f"/fixture-probe-{n}", headers={"x-forwarded-for": OUTSIDE})
            await self.http.request("PROPFIND", "/fixture-probe-x")
            self.assertEqual((await self.http.get("/.well-known/oauth-protected-resource/mcp")).status_code, 200)
            self.assertEqual((await self.rpc()).status_code, 401)
        other = self.lines("remote_other_path")
        self.assertEqual(len(other), 2)
        self.assertEqual(other[0], {**other[0], "http_method": "GET", "remote_addr": OUTSIDE})
        self.assertNotIn("fixture-probe", self.audit_path.read_text())
        folder = self.root / ".git" / "gizmo-core"
        self.assertNotIn("fixture-probe", "".join(p.read_text() for p in folder.iterdir() if p.is_file()))
        moment = [0.0]
        self.build(other_log=remote.RateLimiter(limit=1, clock=lambda: moment[0]))
        async with self.serving():
            for _ in range(3):
                await self.http.get("/fixture-probe")
            moment[0] += remote.RATE_WINDOW + 1
            await self.http.get("/fixture-probe")
        last = self.lines("remote_other_path")[-1]
        self.assertEqual(last["other_left_out"], 2)  # the count rides on the next line written

    async def test_audit_file_has_start_heartbeat_and_stop_and_is_group_readable(self):
        self.build(heartbeat_seconds=0.01)
        async with self.serving():
            await asyncio.sleep(0.05)
        events = [line["event"] for line in self.lines()]
        self.assertEqual(events[0], "start")
        self.assertIn("heartbeat", events)
        self.assertEqual(events[-1], "stop")
        self.assertEqual(os.stat(self.audit_path).st_mode & 0o777, 0o640)

    async def test_audit_file_is_group_readable_under_a_private_umask(self):
        previous = os.umask(0o077)
        try:
            async with self.serving():
                pass
        finally:
            os.umask(previous)
        self.assertEqual(os.stat(self.audit_path).st_mode & 0o777, 0o640)

    def test_a_file_made_again_after_a_move_is_group_readable_too(self):
        audit = remote.AuditFile(self.audit_path)
        previous = os.umask(0o077)
        try:
            audit.write({"event": "start"})
            os.rename(self.audit_path, self.audit_path.with_name("moved.jsonl"))
            audit.write({"event": "heartbeat"})
        finally:
            os.umask(previous)
        self.assertEqual(os.stat(self.audit_path).st_mode & 0o777, 0o640)
        os.chmod(self.audit_path, 0o600)  # an operator's own change to a file in use stays
        audit.write({"event": "heartbeat"})
        self.assertEqual(os.stat(self.audit_path).st_mode & 0o777, 0o600)

    async def test_a_flood_of_junk_does_not_hide_a_genuine_token_for_someone_else(self):
        self.build(unverified_log=remote.RateLimiter(limit=2), identity_log=remote.RateLimiter(limit=2))
        intruder = fixtures.signed(fixtures.okta_claims(sub="fixture-someone-else"))
        async with self.serving():
            for n in range(5):
                await self.rpc(token=f"fixture-junk-{n}")
            for _ in range(4):
                await self.rpc(token=intruder)
        self.assertEqual([line["reason"] for line in self.lines("remote_request")],
                         ["malformed", "malformed", "wrong_subject", "wrong_subject"])  # each kind has its own cap

    async def test_token_that_expired_moments_ago_is_logged_as_expired(self):
        # The verifiers allow 30 seconds of clock skew; the SDK then refuses the token without a reason.
        async with self.serving():
            response = await self.rpc(token=fixtures.signed(fixtures.okta_claims(exp=int(fixtures.time.time()) - 10)))
            self.assertEqual(response.status_code, 401)
        self.assertEqual([line["reason"] for line in self.lines("remote_request")], ["expired"])

    async def test_caller_address_never_carries_other_text(self):
        async with self.serving():
            await self.rpc(headers={"x-forwarded-for": "fe80::1%fixture words from the caller"})
            await self.http.get("/fixture-probe", headers={"x-forwarded-for": "fe80::1%fixture words"})
        self.assertEqual([line.get("remote_addr") for line in self.lines() if "remote" in line["event"]],
                         ["fe80::1", "fe80::1"])
        self.assertNotIn("fixture words", self.audit_path.read_text())

    async def test_lines_are_written_when_another_user_owns_the_file(self):
        self.audit_path.write_text("")
        errors = io.StringIO()
        with unittest.mock.patch.object(remote.os, "fchmod", side_effect=PermissionError), \
                contextlib.redirect_stderr(errors):
            async with self.serving():
                await self.rpc()
        self.assertEqual([line["event"] for line in self.lines()], ["start", "remote_request", "stop"])
        self.assertEqual(errors.getvalue().count("audit_log_mode_unchanged"), 1)

    async def test_mapped_caller_address_is_logged_as_ipv4(self):
        async with self.serving():
            await self.rpc(headers={"x-forwarded-for": f"::ffff:{INSIDE}"})
        self.assertEqual(self.lines("remote_request")[0]["remote_addr"], INSIDE)


class FakeRunner:
    """Stands in for subprocess.run: records each command and answers from per-command scripts."""

    def __init__(self):
        self.calls = []
        self.results = {}  # program name -> list of (returncode, stdout), the last one repeating

    def __call__(self, command, input=None, env=None, **_):
        self.calls.append({"command": command, "input": input, "env": env})
        script = self.results.get(command[0], [(0, b"")])
        code, out = script.pop(0) if len(script) > 1 else script[0]
        return subprocess.CompletedProcess(command, code, stdout=out, stderr=b"")

    def sent(self, program="fixture-notify"):
        return [json.loads(call["input"]) for call in self.calls if call["command"][0] == program]


class WatchCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.audit = self.base / "audit.jsonl"
        self.audit.write_text("")
        self.now = [datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc)]
        self.runner = FakeRunner()

    def watcher(self, **settings):
        # These tests write no heartbeats, so the silence check waits a day unless a test sets it.
        config = {"audit_log": str(self.audit), "state_dir": str(self.base / "watch"),
                  "alert_command": ["fixture-notify"], "silence_minutes": 24 * 60, **settings}
        path = self.base / "watch.json"
        path.write_text(json.dumps(config))
        self.config = watch.load_config(path)
        self.watch = watch.Watcher(self.config, clock=lambda: self.now[0], runner=self.runner)
        self.watch.step()
        return self.watch

    def write(self, *lines):
        with open(self.audit, "a") as handle:
            for line in lines:
                handle.write(json.dumps({"v": 1, "ts": self.now[0].strftime("%Y-%m-%dT%H:%M:%SZ"), **line}) + "\n")

    def saved(self, name, binary=False):
        """Everything the watcher kept under this name, over all days."""
        data = b"".join(path.read_bytes() for path in sorted((self.base / "watch").glob(f"{name}-*.jsonl")))
        return data if binary else data.decode()

    def advance(self, **delta):
        self.now[0] += timedelta(**delta)

    def kinds(self):
        return [message["kind"] for message in self.runner.sent()]


def accepted(tool="get_context", **extra):
    return {"event": "remote_request", "client_id": "fixture-connector", "subject_hash": "0" * 16,
            "method": "tools/call", "tool": tool, "outcome": "ok", "status": 200, **extra}


def rejected(reason, **extra):
    return {"event": "remote_request", "client_id": None, "subject_hash": None, "method": "tools/list",
            "tool": None, "outcome": "unauthorized", "status": 401, "reason": reason, **extra}


class WatcherAlertTests(WatchCase):
    def normal_day(self):
        self.write({"event": "start", "mode": "serve-http"})
        for minute in range(60):
            self.write({"event": "heartbeat"}, accepted("get_context", remote_addr=INSIDE),
                       accepted("capture_input", remote_addr=INSIDE))
            if minute % 15 == 0:  # the connector's token expires and it refreshes
                self.write(rejected("expired", remote_addr=INSIDE), accepted("discover", remote_addr=INSIDE))
            if minute == 30:
                self.write({"event": "remote_other_path", "http_method": "GET"})
            self.watch.step()
            self.advance(minutes=1)

    def test_normal_use_with_token_refreshes_raises_no_alert(self):
        self.runner.results["fixture-tunnel"] = [(0, b"fixture tunnel routes\n")]
        self.watcher(expected_networks=["192.0.2.0/24"], tunnel_command=["fixture-tunnel"], tunnel_minutes=5,
                     silence_minutes=3,
                     reads={"count": 120, "minutes": 10}, rejections={"count": 3, "minutes": 5})
        self.normal_day()
        self.assertEqual(self.kinds(), [])
        self.assertGreater(len([c for c in self.runner.calls if c["command"] == ["fixture-tunnel"]]), 5)
        self.assertEqual(self.saved("alerts"), "")

    def test_each_alert_fires_once(self):
        cases = {
            "token_wrong_identity": lambda: self.write(rejected("wrong_subject")),
            "unexpected_network": lambda: self.write(accepted(remote_addr=OUTSIDE), accepted(remote_addr=INSIDE)),
            "read_burst": lambda: self.write(*[accepted("get_context", remote_addr=INSIDE)] * 6),
            "withdrawal_burst": lambda: self.write(*[accepted("withdraw_record", remote_addr=INSIDE)] * 4),
            "rejection_flood": lambda: self.write(*[rejected("bad_signature")] * 6, *[rejected("expired")] * 20),
        }
        for kind, trigger in cases.items():
            with self.subTest(kind=kind):
                self.setUp()
                self.watcher(expected_networks=["192.0.2.0/24"], reads={"count": 5, "minutes": 10},
                             withdrawals={"count": 3, "minutes": 60}, rejections={"count": 5, "minutes": 5})
                self.write({"event": "start"})
                trigger()
                self.watch.step()
                self.advance(seconds=30)
                self.watch.step()
                self.assertEqual(self.kinds(), [kind])

    def test_every_remote_write_tool_is_known_as_one(self):
        root, _ = core_fixture(self)
        names = {profile: {tool.name for tool in asyncio.run(server.list_tools())}
                 for profile, server in remote.build_servers(root).items()}
        read, write = sorted(names.values(), key=len)
        self.assertTrue(read < write)
        self.assertEqual(write - read - watch.WRITE_TOOLS, set())
        self.assertEqual(read & watch.WRITE_TOOLS, set())

    def test_wrong_client_is_an_identity_alert_too(self):
        self.watcher()
        self.write(rejected("wrong_client", remote_addr=OUTSIDE))
        self.watch.step()
        [message] = self.runner.sent()
        self.assertEqual((message["kind"], message["details"]), ("token_wrong_identity",
                                                                 {"reason": "client", "remote_addr": OUTSIDE}))

    def test_audit_log_stopping_alerts_once_and_not_after_a_clean_stop(self):
        self.watcher(silence_minutes=3)
        self.write({"event": "start"})
        self.watch.step()
        for _ in range(10):
            self.advance(minutes=1)
            self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_stopped"])
        self.write({"event": "heartbeat"}, {"event": "stop"})
        self.watch.step()
        self.write({"event": "start"}, {"event": "stop"})  # a quick restart says nothing
        self.advance(minutes=2)
        self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_stopped"])
        for _ in range(3):  # but a server that stays stopped is reported once: its user can write that line too
            self.advance(minutes=30)
            self.watcher(silence_minutes=3)
        self.assertEqual(self.kinds(), ["audit_log_stopped", "server_stopped"])

    def test_shrinking_or_rewriting_the_audit_log_alerts(self):
        self.watcher()
        self.write({"event": "start"}, accepted(), accepted())
        self.watch.step()
        copy = self.saved("audit-copy")
        text = self.audit.read_text()
        self.audit.write_text(text.splitlines(keepends=True)[0])  # same file, cut short
        self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_shrank"])
        self.write(accepted())
        self.watch.step()
        current = self.audit.read_text()
        self.audit.write_text(current.replace("get_context", "discover_xx"))  # same length, altered in place
        self.watch.step()
        replacement = self.base / "replacement.jsonl"
        replacement.write_text(current)
        os.replace(replacement, self.audit)  # a new file in its place
        self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_shrank", "audit_log_rewritten"])  # the second is grouped
        self.advance(minutes=20)
        self.watch.step()
        self.assertEqual(self.runner.sent()[-1]["grouped"], 1)
        self.assertTrue(self.saved("audit-copy").startswith(copy))

    def test_a_change_in_what_the_tunnel_publishes_alerts(self):
        self.runner.results["fixture-tunnel"] = [(0, b"route A\n"), (0, b"route A\n"), (0, b"route B\n"), (1, b"")]
        self.watcher(tunnel_command=["fixture-tunnel"], tunnel_minutes=5)
        for _ in range(4):
            self.advance(minutes=5)
            self.watch.step()
        self.assertEqual(self.kinds(), ["tunnel_changed", "tunnel_check_failed"])
        self.assertNotIn("route", json.dumps(self.runner.sent()))

    def test_first_pass_treats_existing_lines_as_history(self):
        self.write({"event": "start"}, *[rejected("wrong_subject")] * 3, *[accepted("withdraw_record")] * 10)
        self.watcher(withdrawals={"count": 3, "minutes": 60})
        self.assertEqual(self.kinds(), [])
        self.assertTrue(self.watch.running)


class RestartAndEdgeTests(WatchCase):
    """Cases where a watcher could miss something, or cry wolf."""

    def restart(self, **settings):
        """A new process on the same state folder."""
        return self.watcher(**settings)

    def test_unreadable_audit_log_is_reported_once_and_again_after_it_recovers(self):
        self.watcher(silence_minutes=3)
        self.write({"event": "start"})
        self.watch.step()
        self.audit.chmod(0)
        self.addCleanup(self.audit.chmod, 0o600)
        if os.access(self.audit, os.R_OK):
            self.skipTest("this user can read any file")
        for _ in range(30):
            self.advance(minutes=1)
            self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_unreadable"])
        self.restart(silence_minutes=3)
        self.assertEqual(self.kinds(), ["audit_log_unreadable"])
        self.audit.chmod(0o600)
        self.write(accepted())
        self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_unreadable"])  # the same file, unchanged: no tampering alert
        self.advance(minutes=20)
        self.watch.step()
        self.audit.chmod(0)
        self.watch.step()
        self.assertEqual(self.kinds().count("audit_log_unreadable"), 2)

    def test_audit_log_that_was_never_readable_is_reported(self):
        self.audit.unlink()
        self.watcher()
        self.assertEqual(self.kinds(), ["audit_log_unreadable"])

    def test_backlog_after_downtime_counts_when_it_was_written(self):
        settings = {"close_command": ["fixture-close"], "close_on": ["withdrawal_burst"]}
        self.watcher(**settings)
        self.write({"event": "start"})
        self.watch.step()
        for _ in range(6):
            self.advance(hours=12)
            self.write(accepted("withdraw_record"))
        self.restart(**settings)
        self.assertNotIn("withdrawal_burst", self.kinds())
        self.assertNotIn("endpoint_closed", self.kinds())
        for _ in range(6):  # a real burst while the watcher was down is still found
            self.advance(minutes=1)
            self.write(accepted("withdraw_record"))
        self.advance(hours=5)
        self.restart(**settings)
        self.assertEqual([k for k in self.kinds() if k != "daily_summary"], ["withdrawal_burst", "endpoint_closed"])

    def test_false_times_do_not_hide_a_burst(self):
        self.watcher(withdrawals={"count": 3, "minutes": 60})
        for n in range(5):
            self.write({**accepted("withdraw_record"), "ts": f"2020-01-0{n + 1}T00:00:00Z"})
        self.watch.step()
        self.assertEqual(self.kinds(), ["withdrawal_burst"])

    def test_bursts_add_up_across_single_passes(self):
        for _ in range(4):
            self.restart(withdrawals={"count": 3, "minutes": 60})
            self.write(accepted("withdraw_record"))
            self.advance(minutes=1)
        self.restart(withdrawals={"count": 3, "minutes": 60})
        self.assertEqual(self.kinds(), ["withdrawal_burst"])

    def test_single_passes_detect_silence(self):
        self.watcher(silence_minutes=3)
        self.write({"event": "start"})
        for _ in range(10):
            self.restart(silence_minutes=3)
            self.advance(minutes=1)
        self.assertEqual(self.kinds(), ["audit_log_stopped"])

    def test_failed_delivery_is_retried_by_a_later_pass(self):
        self.runner.results["fixture-notify"] = [(1, b""), (0, b"")]
        self.watcher()
        self.write(rejected("wrong_subject"))
        self.watch.step()
        self.advance(seconds=61)
        self.restart()
        records = [json.loads(line) for line in self.saved("deliveries").splitlines()]
        self.assertEqual([(r["attempt"], r["delivered"]) for r in records], [(1, False), (2, True)])

    def test_grouping_survives_a_restart(self):
        self.watcher()
        for _ in range(3):
            self.write(rejected("wrong_subject"))
            self.restart()
        self.assertEqual(self.kinds(), ["token_wrong_identity"])
        self.advance(minutes=16)
        self.restart()
        self.assertEqual(self.runner.sent()[-1]["grouped"], 2)

    def test_close_command_is_not_repeated_after_a_restart_but_a_failed_one_is(self):
        self.runner.results["fixture-close"] = [(1, b""), (0, b"")]
        closes = lambda: len([c for c in self.runner.calls if c["command"][0] == "fixture-close"])
        for expected in (1, 2, 2):  # failed, then worked, then left alone
            self.restart(close_command=["fixture-close"])
            self.write(rejected("wrong_subject"))
            self.watch.step()
            self.assertEqual(closes(), expected)
            self.advance(minutes=1)
        self.advance(minutes=61)
        self.restart(close_command=["fixture-close"])
        self.write(rejected("wrong_subject"))
        self.watch.step()
        self.assertEqual(closes(), 3)

    def test_a_failing_close_command_runs_once_a_pass(self):
        self.runner.results["fixture-close"] = [(1, b"")]
        closes = lambda: len([c for c in self.runner.calls if c["command"][0] == "fixture-close"])
        settings = {"close_command": ["fixture-close"]}
        self.watcher(**settings)
        self.write(*[rejected("wrong_subject")] * 60)
        self.watch.step()
        self.assertEqual(closes(), 1)
        self.restart(**settings)  # its first pass tries again for the alerts that came after the failure
        self.assertEqual(closes(), 2)
        for _ in range(3):  # and then not until the next serious alert
            self.watch.step()
        self.assertEqual(closes(), 2)
        self.runner.results["fixture-close"] = [(1, b""), (0, b"")]
        self.write(*[rejected("wrong_subject")] * 60)
        for _ in range(3):
            self.watch.step()
        self.assertEqual(closes(), 4)

    def sleeping(self):
        """A watcher whose computer can sleep: wall time moves, awake time doesn't."""
        self.up = [1000.0]
        self.watcher(silence_minutes=10)
        self.watch = watch.Watcher(self.config, clock=lambda: self.now[0], runner=self.runner, awake=lambda: self.up[0])
        self.write({"event": "start"})
        self.watch.step()

    def test_computer_sleep_is_not_silence(self):
        self.sleeping()
        self.advance(hours=8)  # asleep
        self.up[0] += 5
        self.watch.step()
        self.assertEqual(self.kinds(), [])
        self.advance(minutes=11)  # awake again, and the server still writes nothing
        self.up[0] += 11 * 60
        self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_stopped"])

    def test_computer_restart_starts_the_silence_count_again(self):
        self.sleeping()
        self.advance(hours=1)
        self.up[0] = 3.0
        self.watch = watch.Watcher(self.config, clock=lambda: self.now[0], runner=self.runner, awake=lambda: self.up[0])
        self.watch.step()
        self.assertEqual(self.kinds(), [])
        self.advance(minutes=11)
        self.up[0] += 11 * 60
        self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_stopped"])  # the server never came back

    def test_edit_in_the_middle_of_a_long_file_alerts(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self.watcher()
                self.write({"event": "start"}, *[accepted("capture_input")] * 100, accepted("get_context"),
                           *[accepted("capture_input")] * 100)
                self.watch.step()
                raw = self.audit.read_bytes()
                at = raw.index(b"get_context")
                self.assertTrue(4096 < at < len(raw) - 2 * 4096)
                with open(self.audit, "r+b") as handle:
                    handle.seek(at)
                    handle.write(b"discover_xx")
                self.restart() if restart else self.watch.step()
                self.assertEqual(self.kinds(), ["audit_log_rewritten"])
                self.watch.step()
                self.assertEqual(self.kinds(), ["audit_log_rewritten"])

    def test_large_file_is_compared_in_full_now_and_then(self):
        original, watch.FULL_CHECK_BYTES = watch.FULL_CHECK_BYTES, 1024
        self.addCleanup(setattr, watch, "FULL_CHECK_BYTES", original)
        self.watcher(verify_minutes=5)
        self.write({"event": "start"}, *[accepted("capture_input")] * 100, accepted("get_context"),
                   *[accepted("capture_input")] * 100)
        self.watch.step()
        self.watch.step()
        with open(self.audit, "r+b") as handle:
            handle.seek(self.audit.read_bytes().index(b"get_context"))
            handle.write(b"discover_xx")
        self.write({"event": "heartbeat"})
        self.watch.step()
        self.advance(minutes=6)
        self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_rewritten"])

    def test_accepted_call_without_an_address_alerts_only_when_networks_are_set(self):
        self.watcher()
        self.write(accepted())
        self.watch.step()
        self.assertEqual(self.kinds(), [])
        self.restart(expected_networks=["192.0.2.0/24"])
        self.write(accepted(), accepted(remote_addr="fixture-not-an-address"))
        self.watch.step()
        # The server never writes text that isn't an address, so that line also counts as malformed.
        self.assertEqual(self.kinds(), ["caller_unknown", "audit_log_malformed"])

    def test_mapped_address_inside_the_network_does_not_alert(self):
        self.watcher(expected_networks=["192.0.2.0/24"])
        self.write(accepted(remote_addr=f"::ffff:{INSIDE}"))
        self.watch.step()
        self.assertEqual(self.kinds(), [])
        self.write(accepted(remote_addr=f"::ffff:{OUTSIDE}"))
        self.watch.step()
        self.assertEqual(self.kinds(), ["unexpected_network"])

    def test_bad_settings_are_refused_with_a_plain_message(self):
        path = self.base / "bad.json"
        for bad in ({"expected_network": ["192.0.2.0/24"]}, {"close_comand": ["fixture-close"]},
                    {"reads": {"cuont": 5}}, {"retry_later_minutes": 0},
                    {"keep_days": 900000}, {"expected_networks": [1]}, {"expected_networks": ""},
                    {"expected_networks": "192.0.2.0/24"}, {"expected_networks": False},
                    {"keep_days": 1.5}, {"day_megabytes": 0}, {"group_minutes": "15"}, {"poll_seconds": 0}, {"silence_minutes": True}, {"retry_attempts": 1.5},
                    {"reads": {"count": "many", "minutes": 10}}, {"withdrawals": 5}, {"rejections": {"count": 3, "minutes": -1}},
                    {"close_on": "tunnel_changed"}, {"close_on": ["endpoint_closed"]}, {"close_on": [["tunnel_changed"]]}):
            path.write_text(json.dumps({"audit_log": str(self.audit), "state_dir": str(self.base / "watch"),
                                        "alert_command": ["fixture-notify"], **bad}))
            with self.subTest(bad=bad):
                self.assertRaises(ValueError, watch.load_config, path)

    def test_state_folder_must_be_closed_to_others(self):
        self.watcher()
        (self.base / "watch").chmod(0o755)
        with self.assertRaises(PermissionError):
            watch.check_state_dir(self.config)
        for command in (["test-alert"], ["summary"]):
            result = subprocess.run([sys.executable, "-c", "from gizmo_core import watch; watch()", "--config",
                                     str(self.base / "watch.json"), *command], capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 1)
            self.assertIn("chmod 700", result.stderr)

    def test_damaged_state_does_not_stop_the_watcher(self):
        self.watcher()
        state = self.base / "watch" / "state.json"
        data = json.loads(state.read_text())
        state.write_text(json.dumps({**data, "bursts": {"reads": 3}, "notifier": [], "last_line": "soon", "closed_at": 7}))
        with contextlib.redirect_stderr(io.StringIO()):
            self.restart()
        self.write(rejected("wrong_subject"))
        self.watch.step()
        self.assertEqual(self.kinds(), ["token_wrong_identity"])


class MissingLogTests(WatchCase):
    """The watcher's command when the log is gone or not the server's: these run main() as a scheduler would."""

    def once(self):
        """One run --once as another user than the one that owns the files here."""
        real = os.getuid()
        owner = unittest.mock.patch.object(watch, "check_state_dir")  # the state folder is this user's
        errors = io.StringIO()
        with owner, unittest.mock.patch.object(watch.os, "geteuid", lambda: self.uid or real + 1), \
                unittest.mock.patch.object(watch, "Watcher", lambda config: self.make(config)), \
                contextlib.redirect_stderr(errors):
            try:
                watch.main(["--config", str(self.base / "watch.json"), "run", "--once"])
            except SystemExit:
                return errors.getvalue()
        return None

    def setUp(self):
        super().setUp()
        self.uid = None
        real = watch.Watcher
        self.make = lambda config: real(config, clock=lambda: self.now[0], runner=self.runner)

    def test_a_removed_log_is_reported_by_single_passes_and_restarts(self):
        self.watcher()
        self.write({"event": "start"})
        self.assertIsNone(self.once())
        self.audit.unlink()
        for _ in range(3):
            self.assertIsNone(self.once())
            self.advance(minutes=1)
        self.assertEqual(self.kinds(), ["audit_log_rewritten", "audit_log_unreadable"])

    def test_a_closed_folder_is_reported(self):
        self.watcher()
        folder = self.base / "server"
        folder.mkdir()
        self.audit = folder / "audit.jsonl"
        self.write({"event": "start"})
        self.watcher()
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        self.runner.calls.clear()
        self.assertIsNone(self.once())
        self.assertEqual(self.kinds(), ["audit_log_unreadable"])

    def test_a_log_never_read_is_a_setup_mistake(self):
        self.watcher()
        (self.base / "watch" / "state.json").unlink()
        self.audit.unlink()
        self.assertIn("start serve-http", self.once())
        self.audit.symlink_to(self.base / "watch.json")
        self.assertIn("not a link", self.once())

    def test_a_log_that_now_belongs_to_the_watcher_is_reported_before_it_refuses(self):
        self.watcher()
        self.write({"event": "start"})
        self.assertIsNone(self.once())
        self.uid = os.getuid()
        for _ in range(3):
            self.assertIn("different OS user", self.once())
        self.assertEqual(self.kinds(), ["audit_log_unreadable"])


class KeptFilesTests(WatchCase):
    def test_a_link_to_the_watchers_own_copy_is_not_read(self):
        for link in (os.symlink, os.link):
            with self.subTest(link=link.__name__):
                self.setUp()
                self.watcher()
                self.write({"event": "start"}, accepted())
                self.watch.step()
                [copy] = (self.base / "watch").glob("audit-copy-*.jsonl")
                self.audit.unlink()
                link(copy, self.audit)
                for _ in range(6):
                    self.advance(minutes=1)
                    self.watch.step()
                self.assertEqual(self.kinds(), ["audit_log_unreadable"])
                self.assertEqual(len(self.saved("audit-copy").splitlines()), 2)

    def test_a_full_copy_is_reported_and_lines_are_still_checked(self):
        self.watcher(day_megabytes=0.01)
        for _ in range(3):
            self.write({"event": "start"}, *[accepted()] * 100)
            self.watch.step()
        self.write(rejected("wrong_subject"))
        self.watch.step()
        self.assertEqual(self.kinds(), ["audit_copy_full", "read_burst", "token_wrong_identity"])
        kept = self.saved("audit-copy")
        self.assertLessEqual(len(kept), 0.01 * 1024 * 1024)
        self.assertTrue(all(json.loads(line) for line in kept.splitlines()))
        self.advance(days=1)
        self.write(accepted())
        self.watch.step()
        self.assertTrue(self.runner.sent()[-1]["details"]["incomplete"])
        self.assertGreater(len(self.saved("audit-copy")), len(kept))

    def test_only_the_newest_days_are_kept(self):
        self.watcher(keep_days=3, silence_minutes=30 * 24 * 60)
        for _ in range(6):
            self.write(accepted(), rejected("wrong_subject"))
            self.watch.step()
            self.advance(days=1)
        for name in ("audit-copy", "alerts", "deliveries"):
            days = sorted(path.stem[-10:] for path in (self.base / "watch").glob(f"{name}-*.jsonl"))
            self.assertEqual(days, ["2026-03-05", "2026-03-06", "2026-03-07"], name)


class ReplacedFileTests(WatchCase):
    def replace(self, *lines):
        """A new file in the old one's place, as the server's user could leave it. Made beside the old one first:
        Linux may give a file made after a delete the same inode, and then it looks like one changed in place."""
        new = self.base / "new.jsonl"
        new.write_text("")
        os.replace(new, self.audit)
        self.write(*lines)

    def test_a_stop_line_does_not_hide_a_replaced_file_or_what_is_in_it(self):
        for gone_first in (False, True):
            with self.subTest(gone_first=gone_first):
                self.setUp()
                self.watcher()
                self.write({"event": "start"}, {"event": "heartbeat"})
                self.watch.step()
                self.write({"event": "stop"})
                self.watch.step()
                self.advance(minutes=1)
                if gone_first:  # a pass while no file is there
                    self.audit.rename(self.base / "taken")
                    self.watcher()
                    self.audit.write_text("")
                self.replace({"event": "start"}, rejected("wrong_subject"), accepted("withdraw_record"))
                self.watcher()
                self.assertEqual(self.kinds(), ["audit_log_rewritten", "token_wrong_identity"])

    def test_lines_in_a_file_changed_in_place_are_checked(self):
        for padding, kind in ((0, "audit_log_shrank"), (9, "audit_log_rewritten")):
            with self.subTest(kind=kind):
                self.setUp()
                self.watcher(silence_minutes=3)
                self.write({"event": "start"}, *[{"event": "heartbeat"}] * 6)
                old = self.now[0].strftime("%Y-%m-%dT%H:%M:%SZ")
                self.watch.step()
                self.advance(minutes=2)
                self.write({"event": "heartbeat"})
                self.watch.step()
                self.advance(minutes=2)
                inode = self.audit.stat().st_ino
                self.audit.write_text("")
                self.write({"event": "stop", "ts": old}, rejected("wrong_subject"), *[{"event": "heartbeat"}] * padding)
                self.assertEqual(self.audit.stat().st_ino, inode)
                self.watcher(silence_minutes=3)
                self.assertEqual(self.kinds(), [kind, "token_wrong_identity"])
                copy = self.saved("audit-copy")
                self.assertEqual((copy.count('"stop"'), copy.count("wrong_subject")), (1, 1))
                for _ in range(5):
                    self.advance(minutes=1)
                    self.watch.step()
                self.assertEqual(self.kinds()[2:], ["audit_log_stopped"])

    def test_backdated_lines_in_a_changed_file_are_checked_and_copied(self):
        for in_place in (False, True):
            with self.subTest(in_place=in_place):
                self.setUp()
                self.watcher(expected_networks=["192.0.2.0/24"])
                self.write({"event": "start"}, accepted(remote_addr=INSIDE), accepted(remote_addr=INSIDE))
                old = self.now[0].strftime("%Y-%m-%dT%H:%M:%SZ")
                self.watch.step()
                self.advance(hours=3)
                self.watch.step()
                text = self.audit.read_text()
                self.audit.write_text("") if in_place else self.replace()
                self.write(accepted("withdraw_record", remote_addr=OUTSIDE, ts=old))
                with open(self.audit, "a") as handle:
                    handle.write(text)
                self.watch.step()
                self.assertEqual(self.kinds(), ["audit_log_rewritten", "unexpected_network"])
                self.assertEqual(self.saved("audit-copy").count(OUTSIDE), 1)
                self.assertEqual(self.watch.summary("2026-03-02")["accepted"], 3)

    def test_an_old_stop_line_does_not_end_the_silence_check(self):
        self.watcher(silence_minutes=3)
        self.write({"event": "start"})
        self.watch.step()
        old = self.now[0].strftime("%Y-%m-%dT%H:%M:%SZ")
        self.advance(minutes=2)
        self.write({"event": "heartbeat"})
        self.watch.step()
        self.replace({"event": "stop", "ts": old})
        for _ in range(6):
            self.advance(minutes=1)
            self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_rewritten", "server_stopped"])

    def test_lines_kept_by_a_shortened_file_count_once_in_the_summary(self):
        self.watcher()
        self.write({"event": "start"}, *[accepted()] * 4)
        self.watch.step()
        self.advance(minutes=5)
        self.watch.step()
        text = self.audit.read_text()
        self.audit.write_text("".join(text.splitlines(keepends=True)[:3]))
        self.watch.step()
        self.assertEqual(self.watch.summary("2026-03-02")["accepted"], 4)

    def test_the_servers_lines_are_never_taken_for_old_ones(self):
        self.watcher()
        server = remote.AuditFile(self.audit, clock=lambda: self.now[0])
        at = self.now[0]
        server.write(rejected("wrong_subject"))
        self.watch.step()
        self.advance(minutes=20)
        self.replace()
        now, self.now[0] = self.now[0], at
        server.write(rejected("wrong_subject"))  # the same second and the same content
        self.now[0] = now
        self.watch.step()
        self.assertEqual(self.kinds().count("token_wrong_identity"), 2)

    def test_the_longest_keep_days_survives_midnight(self):
        self.watcher(keep_days=watch.MAX_KEEP_DAYS)
        self.advance(days=1)
        self.watch.step()
        self.assertEqual(self.kinds(), ["daily_summary"])

    def test_old_lines_in_a_replaced_file_are_not_checked_again(self):
        self.watcher(withdrawals={"count": 3, "minutes": 60})
        self.write({"event": "start"}, *[accepted("withdraw_record")] * 3, rejected("wrong_subject"))
        self.watch.step()
        self.advance(hours=2)
        self.watch.step()
        self.runner.calls.clear()
        text = self.audit.read_text()
        self.replace()
        self.audit.write_text(text + text.splitlines(keepends=True)[1])
        self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_rewritten"])
        self.write(rejected("wrong_client"))
        self.advance(minutes=20)
        self.watch.step()
        self.assertEqual(self.kinds()[-1], "token_wrong_identity")

    def test_cutting_the_file_after_a_stop_line_alerts(self):
        self.watcher()
        self.write({"event": "start"}, accepted(), {"event": "stop"})
        self.watch.step()
        self.audit.write_text("")
        self.watch.step()
        self.assertEqual(self.kinds(), ["audit_log_shrank"])


class HostileFileTests(WatchCase):
    """The server's user controls every byte of the audit file. None of them may stop the watcher."""

    ODD = [None, True, False, 0, -1, 1.5, 10**400, float("nan"), float("inf"), "", "x" * 5000, "\x00", "\ud800",
           "fe80::1%\x00", "0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59", "2026-03-02", [], ["x"], {},
           {"x": ["y"]}]
    FIELDS = ("event", "reason", "tool", "outcome", "method", "client_id", "remote_addr", "ts",
              "unverified_left_out", "other_left_out", "v", "status", "subject_hash")

    def raw(self, data):
        with open(self.audit, "ab") as handle:
            handle.write(data)

    def assert_still_alerts(self):
        """The watcher, then a fresh one on its saved state, keep working and see a real alert."""
        self.watch.step()
        self.watcher(**self.settings)
        for _ in range(2):  # the first sends any grouped alert and opens a new window; the second ends it
            self.advance(minutes=20)
            self.watch.step()
        self.runner.calls.clear()
        self.write(rejected("wrong_client"))
        self.watch.step()
        self.assertIn("token_wrong_identity", self.kinds())
        self.watch.summary("2026-03-02")

    def start(self, **settings):
        self.settings = {"expected_networks": ["192.0.2.0/24"], "close_command": ["fixture-close"], **settings}
        self.watcher(**self.settings)
        self.write({"event": "start"})
        self.watch.step()

    def test_every_field_survives_every_odd_value(self):
        bases = [accepted(remote_addr=INSIDE), accepted("withdraw_record", remote_addr=OUTSIDE),
                 rejected("wrong_subject", remote_addr=OUTSIDE), {"event": "remote_other_path"}, {"event": "stop"}]
        self.start()
        for field in self.FIELDS:
            with self.subTest(field=field):
                self.write(*[{**base, field: value} for base in bases for value in self.ODD])
                self.assert_still_alerts()

    def test_a_list_as_the_event_alerts_and_is_copied_once(self):
        for line in ({"event": ["x"]}, rejected(["wrong_subject"]), accepted({"x": 1}, remote_addr=INSIDE)):
            with self.subTest(line=line):
                self.setUp()
                self.start()
                self.write(line)
                for _ in range(3):
                    self.watcher(**self.settings)
                self.assertEqual(self.kinds(), ["audit_log_malformed"])
                self.assertEqual(self.saved("audit-copy", binary=True), self.audit.read_bytes())

    def test_an_odd_field_does_not_hide_the_rest_of_its_line(self):
        self.start()
        self.write(rejected("wrong_subject", tool=["x"], remote_addr="fe80::1%fixture words"))
        self.watch.step()
        self.assertEqual(sorted(self.kinds()), ["audit_log_malformed", "endpoint_closed", "token_wrong_identity"])
        self.assertNotIn("fixture words", json.dumps(self.runner.sent()))

    def test_lines_that_are_not_json_objects(self):
        for data in (b"\n", b"\n\n\n", b"not json\n", b"\xff\xfe\x00\n", b"null\n", b"[1]\n", b'"text"\n',
                     b"[" * 200_000 + b"\n", b'{"event":' * 50_000 + b"\n", b"9" * 10_000 + b"\n", b"\x00" * 5000 + b"\n",
                     b'{"event": "heartbeat"\n', b'{"event": "start"}\r{"event": "stop"}\n'):
            with self.subTest(data=data[:20]):
                self.setUp()
                self.start()
                self.raw(data)
                self.watch.step()
                self.assertEqual(self.kinds(), ["audit_log_malformed"])
                self.assert_still_alerts()

    def test_odd_lines_already_in_the_file_do_not_stop_the_first_pass(self):
        self.write(*[{field: value} for field in self.FIELDS for value in self.ODD])
        self.start()
        self.assert_still_alerts()

    def test_random_lines_never_stop_the_watcher(self):
        chance = random.Random(20260302)
        names = ["remote_request", "start", "stop", "heartbeat", "wrong_subject", "unauthorized", "forbidden", "ok",
                 "tools/call", "withdraw_input", "get_context", INSIDE, OUTSIDE, "2026-03-02T09:00:00Z", 1, 7]
        self.start()
        for _ in range(40):
            for _ in range(25):
                line = {field: chance.choice(names + self.ODD) for field in self.FIELDS if chance.random() < 0.8}
                data = json.dumps(line).encode()
                if chance.random() < 0.3:
                    spot = chance.randrange(len(data))
                    data = data[:spot] + chance.randbytes(chance.randrange(4)) + data[spot + chance.randrange(3):]
                self.raw(data + b"\n")
            self.watch.step()
            self.advance(seconds=30)
        self.assert_still_alerts()

    def test_a_pipe_or_folder_in_place_of_the_file_is_reported_not_waited_on(self):
        for make in (os.mkfifo, os.mkdir):
            with self.subTest(make=make.__name__):
                self.setUp()
                self.start()
                self.audit.unlink()
                make(self.audit)
                self.watch.step()
                self.watch.step()
                self.assertEqual(self.kinds(), ["audit_log_unreadable"])

    def test_a_long_file_is_read_in_parts_without_false_bursts(self):
        limits = {"withdrawals": {"count": 3, "minutes": 60}, "expected_networks": []}
        with unittest.mock.patch.object(watch, "MAX_PASS_BYTES", 600):
            for _ in range(6):  # history, seen at the first pass
                self.write(accepted("withdraw_record"))
                self.advance(minutes=1)
            self.start(**limits)
            for _ in range(10):
                self.watch.step()
            for _ in range(6):  # ordinary use while the watcher was off, hours apart
                self.advance(hours=12)
                self.write(accepted("withdraw_record"))
            for _ in range(10):
                self.watcher(**self.settings)
            self.assertNotIn("withdrawal_burst", self.kinds())
            self.assertEqual(self.saved("audit-copy", binary=True), self.audit.read_bytes())
            self.raw(b"x" * 5000)  # a line that never ends
            for _ in range(10):
                self.watch.step()
            self.assertIn("audit_log_malformed", self.kinds())
            self.assertLess(len(self.audit.read_bytes()) - self.watch.state["offset"], 600)


class DeliveryTests(WatchCase):
    def test_held_alert_goes_out_when_the_next_one_arrives_after_the_window(self):
        settings = {"expected_networks": ["192.0.2.0/24"]}
        for fresh in (False, True):  # one long run, and a new process for each pass
            with self.subTest(fresh=fresh):
                self.setUp()
                self.watcher(**settings)
                addresses = [f"203.0.113.{n}" for n in range(1, 6)]
                for address, minutes in zip(addresses, (10, 10, 30, 5, 60)):
                    self.write(accepted(remote_addr=address))
                    self.watcher(**settings) if fresh else self.watch.step()
                    self.advance(minutes=minutes)
                self.watcher(**settings) if fresh else self.watch.step()
                text = " ".join(message["text"] for message in self.runner.sent())
                for address in addresses:
                    self.assertEqual(text.count(address), 1, text)

    def test_grouped_alert_names_the_other_addresses(self):
        self.watcher(expected_networks=["192.0.2.0/24"])
        others = [f"203.0.113.{n}" for n in range(70, 73)]
        for address in (OUTSIDE, *others, others[0]):
            self.write(accepted(remote_addr=address))
        self.watch.step()
        self.watcher(expected_networks=["192.0.2.0/24"])  # a restart keeps them
        self.advance(minutes=16)
        self.watch.step()
        grouped = self.runner.sent()[-1]
        self.assertEqual(grouped["grouped"], 4)
        for address in others:
            self.assertEqual(grouped["text"].count(address), 1)
        self.assertEqual([d["remote_addr"] for d in grouped["details"]["alerts"]], others)
        self.write(*[accepted(remote_addr=f"203.0.113.{n}") for n in range(100, 120)])
        self.watch.step()
        self.advance(minutes=16)
        self.watch.step()
        grouped = self.runner.sent()[-1]
        self.assertEqual((grouped["grouped"], len(grouped["details"]["alerts"])), (20, watch.HELD_DETAILS))
        self.assertIn("alerts files", grouped["text"])

    def test_repeated_alerts_are_grouped(self):
        self.watcher(group_minutes=15)
        for _ in range(3):
            self.write(rejected("wrong_subject"))
            self.watch.step()
            self.advance(minutes=1)
        self.assertEqual(self.kinds(), ["token_wrong_identity"])
        self.advance(minutes=15)
        self.watch.step()
        grouped = self.runner.sent()[-1]
        self.assertEqual((grouped["kind"], grouped["grouped"]), ("token_wrong_identity", 2))
        self.assertEqual(len(self.saved("alerts").splitlines()), 3)

    def test_failed_delivery_is_retried_and_recorded(self):
        self.runner.results["fixture-notify"] = [(1, b""), (1, b""), (0, b"")]
        self.watcher(retry_seconds=60, retry_attempts=3)
        self.write(rejected("wrong_subject"))
        self.watch.step()
        for _ in range(3):
            self.advance(seconds=61)
            self.watch.step()
        records = [json.loads(line) for line in self.saved("deliveries").splitlines()]
        self.assertEqual([(r["attempt"], r["delivered"]) for r in records], [(1, False), (2, False), (3, True)])
        self.runner.results["fixture-notify"] = [(1, b"")]
        self.write(rejected("bad_signature"), *[rejected("wrong_client")])
        self.advance(minutes=20)
        self.watch.step()
        for _ in range(4):
            self.advance(seconds=61)
            self.watch.step()
        records = [json.loads(line) for line in self.saved("deliveries").splitlines()]
        self.assertEqual([r.get("attempt") for r in records[3:]], [1, 2, 3])
        self.assertNotIn(True, [r["delivered"] for r in records[3:]])

    def test_alerts_from_an_outage_arrive_once_delivery_works_again(self):
        self.runner.results["fixture-notify"] = [(1, b"")]
        self.watcher(retry_attempts=2, group_minutes=1)
        for n in range(8):
            self.write(rejected("wrong_subject", remote_addr=f"198.51.100.{n}"), accepted("withdraw_record"))
            self.advance(minutes=2)
            self.watch.step()
        self.write({"event": ["fixture"]})
        for _ in range(180):  # three hours, as run --once would pass them
            self.advance(minutes=1)
            self.watcher(retry_attempts=2, group_minutes=1)
        late = [r for r in map(json.loads, self.saved("deliveries").splitlines()) if r.get("late")]
        self.assertLess(len(late), 25)  # one try per retry_later_minutes, whatever is waiting
        self.assertEqual({r["kind"] for r in late},  # each gets its turn
                         {"token_wrong_identity", "withdrawal_burst", "audit_log_malformed"})
        self.runner.calls.clear()
        self.runner.results["fixture-notify"] = [(0, b"")]
        for _ in range(30):
            self.advance(minutes=1)
            self.watcher(retry_attempts=2, group_minutes=1)
        sent = {message["kind"]: message for message in self.runner.sent()}
        self.assertEqual(sorted(self.kinds()), ["audit_log_malformed", "token_wrong_identity", "withdrawal_burst"])
        self.assertEqual(sent["token_wrong_identity"]["grouped"], 8)
        self.assertEqual(sent["token_wrong_identity"]["severity"], "critical")
        self.assertIn("2026-03-02T09:02:00Z", sent["token_wrong_identity"]["text"])
        self.assertIn("alerts files", sent["token_wrong_identity"]["text"])

    def test_late_alerts_follow_the_next_delivery_that_works(self):
        self.runner.results["fixture-notify"] = [(1, b""), (0, b"")]
        self.watcher(retry_attempts=1, retry_later_minutes=600)
        self.write(rejected("wrong_subject"))
        self.watch.step()
        self.advance(minutes=1)
        self.watch.step()
        self.assertEqual(len(self.runner.sent()), 1)
        self.write({"event": ["fixture"]})
        self.watch.step()
        self.assertEqual(self.kinds(), ["token_wrong_identity", "audit_log_malformed", "token_wrong_identity"])

    def test_close_command_runs_once_on_a_serious_alert_and_is_off_by_default(self):
        self.watcher()
        self.write(rejected("wrong_subject"))
        self.watch.step()
        self.assertEqual([c for c in self.runner.calls if c["command"][0] == "fixture-close"], [])
        self.setUp()
        self.watcher(close_command=["fixture-close", "--endpoint", "fixture"])
        self.write(*[rejected("bad_signature")] * 3, rejected("wrong_subject"), rejected("wrong_client"))
        self.watch.step()
        self.assertEqual(len([c for c in self.runner.calls if c["command"][0] == "fixture-close"]), 1)
        self.assertEqual(self.kinds(), ["token_wrong_identity", "endpoint_closed"])

    def test_daily_summary_counts_without_content(self):
        self.watcher(silence_minutes=3 * 24 * 60)
        self.write({"event": "start"}, accepted("get_context"), accepted("get_context"), accepted("capture_input"),
                   accepted("discover", client_id="fixture-phone-connector"), rejected("expired"),
                   rejected("bad_signature", unverified_left_out=4), rejected("missing_scope"),
                   {"event": "remote_other_path", "http_method": "GET", "other_left_out": 2}, {"event": "stop"})
        self.watch.step()
        self.advance(days=1)
        self.watch.step()
        [summary] = self.runner.sent()
        self.assertEqual(summary["kind"], "daily_summary")
        self.assertEqual(summary["details"], {
            "day": "2026-03-02", "accepted": 4, "rejected": 7, "other_paths": 3,
            "accepted_by_client_and_tool": {"fixture-connector": {"capture_input": 1, "get_context": 2},
                                            "fixture-phone-connector": {"discover": 1}},
            "rejected_by_reason": {"bad_signature": 1, "expired": 1, "missing_scope": 1, "not_logged": 4}})
        self.advance(hours=1)
        self.watch.step()
        self.assertEqual(self.kinds(), ["daily_summary"])

    def test_days_missed_while_the_watcher_was_off_are_summarized_together(self):
        self.watcher(silence_minutes=30 * 24 * 60)
        self.write({"event": "start"}, accepted())
        self.watch.step()
        self.advance(days=1)
        self.write(accepted(), accepted("discover"))  # read only when the watcher is back
        self.advance(days=4)
        self.watcher(silence_minutes=30 * 24 * 60)
        [message] = self.runner.sent()
        self.assertEqual([(day["day"], day["accepted"]) for day in message["details"]["days"]],
                         [("2026-03-02", 1), ("2026-03-03", 2), ("2026-03-06", 0)])
        for day in ("2026-03-02", "2026-03-03", "2026-03-06"):
            self.assertIn(f"on {day}:", message["text"])
        self.advance(days=1)
        self.watch.step()
        self.assertEqual(self.runner.sent()[-1]["details"]["day"], "2026-03-07")
        self.assertEqual(len(self.runner.sent()), 2)

    def test_summary_waits_for_a_backlog_and_survives_odd_dates(self):
        self.watcher(silence_minutes=30 * 24 * 60)
        self.write({"event": "start"}, *[accepted()] * 40)
        self.advance(days=1)
        with unittest.mock.patch.object(watch, "MAX_PASS_BYTES", 2000):
            self.watch.step()
            self.assertEqual(self.kinds(), [])
            for _ in range(10):
                self.watch.step()
        self.assertEqual([m["details"]["accepted"] for m in self.runner.sent()], [40])
        for saved in ("soon", 7, "2099-01-01"):
            self.watch.state["summarized_through"] = saved
            self.watch.step()
            self.assertEqual(self.watch.state["summarized_through"], "2026-03-03")

    def test_summary_names_a_limited_number_of_clients(self):
        self.watcher()
        self.write(*[accepted(client_id=f"fixture-{n}") for n in range(80)])
        self.watch.step()
        calls = self.watch.summary("2026-03-02")["accepted_by_client_and_tool"]
        self.assertEqual((len(calls), calls["other"]), (51, {"get_context": 30}))

    def test_test_alert_command_delivers_a_sample(self):
        received = self.base / "received.json"
        notify = [sys.executable, "-c", "import os, sys; open(sys.argv[1], 'w').write(os.environ['GIZMO_ALERT_KIND'] "
                  "+ '\\n' + sys.stdin.read())", str(received)]
        config = self.base / "watch.json"
        config.write_text(json.dumps({"audit_log": str(self.audit), "state_dir": str(self.base / "watch"),
                                      "alert_command": notify}))
        command = [sys.executable, "-c", "from gizmo_core import watch; watch()", "--config", str(config), "test-alert"]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"delivered": True})
        kind, payload = received.read_text().split("\n", 1)
        self.assertEqual((kind, json.loads(payload)["kind"]), ("test", "test"))
        config.write_text(json.dumps({"audit_log": str(self.audit), "state_dir": str(self.base / "watch"),
                                      "alert_command": [sys.executable, "-c", "raise SystemExit(3)"]}))
        failed = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(failed.returncode, 1)
        records = self.saved("deliveries").splitlines()
        self.assertEqual(json.loads(records[-1])["exit"], 3)

    def test_watcher_refuses_to_run_as_the_servers_user(self):
        config = self.base / "watch.json"
        config.write_text(json.dumps({"audit_log": str(self.audit), "state_dir": str(self.base / "watch"),
                                      "alert_command": ["fixture-notify"]}))
        loaded = watch.load_config(config)
        with self.assertRaises(PermissionError):
            watch.check_separation(loaded)
        result = subprocess.run([sys.executable, "-c", "from gizmo_core import watch; watch()", "--config", str(config),
                                 "run", "--once"], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 1)
        self.assertIn("different OS user", result.stderr)
        for bad in ({"alert_command": "fixture-notify --shell"}, {"alert_command": None},
                    {"expected_networks": ["fixture-network"]}):
            config.write_text(json.dumps({"audit_log": str(self.audit), "state_dir": str(self.base / "watch"),
                                          "alert_command": ["fixture-notify"], **bad}))
            with self.subTest(bad=bad):
                self.assertRaises(ValueError, watch.load_config, config)


class KeyServer(http.server.BaseHTTPRequestHandler):
    """A loopback issuer: its metadata and signing key over real HTTP."""

    def do_GET(self):
        issuer = f"http://127.0.0.1:{self.server.server_port}"
        answer = {"/.well-known/oauth-authorization-server": {"issuer": issuer, "jwks_uri": issuer + "/keys"},
                  "/keys": {"keys": [fixtures.public_jwk(fixtures.SIGNING_KEY, "fixture-key", alg="RS256")]}}.get(self.path)
        body = json.dumps(answer or {}).encode()
        self.send_response(200 if answer else 404)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class RealServerTests(unittest.TestCase):
    """The installed serve-http command over real connections, since in-process requests skip the web server."""

    def setUp(self):
        self.root, _ = core_fixture(self)
        issuer = http.server.ThreadingHTTPServer(("127.0.0.1", 0), KeyServer)
        threading.Thread(target=issuer.serve_forever, daemon=True).start()
        self.addCleanup(issuer.server_close)
        self.addCleanup(issuer.shutdown)
        self.issuer = f"http://127.0.0.1:{issuer.server_port}"
        self.audit = self.root.parent / "audit.jsonl"

    def serve(self, header):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        process = subprocess.Popen(
            [sys.executable, "-c", "import gizmo_core; gizmo_core.gateway()", "--workspace", str(self.root), "serve-http",
             "--port", str(port), "--resource-url", fixtures.RESOURCE, "--issuer", self.issuer, "--owner-subject",
             fixtures.OWNER, "--allowed-client", fixtures.CLIENT, "--audit-log", str(self.audit),
             "--trusted-proxy-header", header], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        for _ in range(300):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
                return process, port
            time.sleep(0.1)
        self.fail("serve-http did not start listening")

    def token(self, **changes):
        return fixtures.signed(fixtures.okta_claims(iss=self.issuer, **changes))

    def post(self, port, headers, token=None):
        sent = {"accept": "application/json, text/event-stream", **headers,
                **({"authorization": f"Bearer {token}"} if token else {})}
        return httpx.post(f"http://127.0.0.1:{port}/mcp", headers=sent, timeout=30,
                          json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).status_code

    def test_the_proxys_caller_address_is_logged_and_alerts(self):
        self.audit.write_text("")
        config = self.root.parent / "watch.json"
        config.write_text(json.dumps({"audit_log": str(self.audit), "state_dir": str(self.root.parent / "watch"),
                                      "alert_command": ["fixture-notify"], "expected_networks": ["192.0.2.0/24"]}))
        runner = FakeRunner()
        watcher = watch.Watcher(watch.load_config(config), runner=runner)
        watcher.step()
        # Like a tunnel: it connects from this host and says who called, and by which name and scheme.
        forwarded = {"x-forwarded-host": "gizmo.example", "x-forwarded-proto": "https"}
        for header in ("X-Forwarded-For", "X-Fixture-Caller"):
            with self.subTest(header=header):
                runner.calls.clear()
                watcher.notifier.windows.clear()
                before = len(self.audit.read_text().splitlines())
                process, port = self.serve(header)
                sent = {**forwarded, "x-forwarded-for": OUTSIDE}
                self.assertEqual(self.post(port, sent), 401)
                self.assertEqual(self.post(port, {**sent, header.lower(): INSIDE}, self.token()), 200)
                watcher.step()
                self.assertEqual(runner.sent(), [])
                self.assertEqual(self.post(port, {**sent, header.lower(): OUTSIDE}, self.token()), 200)
                self.assertEqual(self.post(port, {**sent, header.lower(): OUTSIDE},
                                           self.token(sub="fixture-someone-else")), 401)
                process.terminate()
                process.wait(timeout=30)
                watcher.step()
                self.assertEqual([m["kind"] for m in runner.sent()], ["unexpected_network", "token_wrong_identity"])
                lines = [json.loads(line) for line in self.audit.read_text().splitlines()[before:]]
                self.assertEqual([line["event"] for line in lines], ["start", *["remote_request"] * 4, "stop"])
                self.assertEqual([line.get("remote_addr") for line in lines[1:-1]],
                                 [OUTSIDE if header == "X-Forwarded-For" else None, INSIDE, OUTSIDE, OUTSIDE])


class EndToEndTests(AuditCase):
    """The server's audit file read by the watcher: alerts fire, and no token or content reaches anything."""

    async def test_server_lines_drive_alerts_and_hold_no_token_argument_or_content(self):
        good = fixtures.signed(fixtures.okta_claims())
        intruder = fixtures.signed(fixtures.okta_claims(sub="fixture-someone-else"))
        expired = fixtures.signed(fixtures.okta_claims(exp=int(fixtures.time.time()) - 120))
        runner = FakeRunner()
        now = [datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc)]
        state = self.root.parent / "watch"
        config = self.root.parent / "watch.json"
        config.write_text(json.dumps({"audit_log": str(self.audit_path), "state_dir": str(state),
                                      "alert_command": ["fixture-notify"], "expected_networks": ["192.0.2.0/24"]}))
        self.audit_path.write_text("")
        watcher = watch.Watcher(watch.load_config(config), clock=lambda: now[0], runner=runner)
        watcher.step()
        inside, outside = {"x-forwarded-for": INSIDE}, {"x-forwarded-for": OUTSIDE}
        async with self.serving():
            discovered = await self.rpc("tools/call", {"name": "discover", "arguments": {}}, good, inside)
            revision = discovered.json()["result"]["structuredContent"]["revision"]
            arguments = {**capture_args(revision, "fixture-remote-op-watch"), "content": PHRASE}
            await self.rpc("tools/call", {"name": "capture_input", "arguments": arguments}, good, inside)
            await self.rpc("tools/call", {"name": "get_context", "arguments": {"query": PHRASE}}, good, inside)
            await self.rpc(token=expired, headers=inside)
            watcher.step()
            self.assertEqual(runner.sent(), [])
            await self.rpc(token=intruder, headers=outside)
            await self.rpc("tools/call", {"name": "get_context", "arguments": {"query": PHRASE}}, good, outside)
            await self.http.get("/fixture-probe", headers=outside)
            watcher.step()
        now[0] += timedelta(days=1)
        watcher.step()
        self.assertEqual([m["kind"] for m in runner.sent()],
                         ["token_wrong_identity", "unexpected_network", "daily_summary"])
        summary = runner.sent()[-1]["details"]
        self.assertEqual(summary["rejected_by_reason"], {"expired": 1, "wrong_subject": 1})
        self.assertEqual(summary["other_paths"], 1)
        self.assertEqual(summary["accepted_by_client_and_tool"],
                         {fixtures.CLIENT: {"capture_input": 1, "discover": 1, "get_context": 2}})
        everything = "".join([self.audit_path.read_text(), *(p.read_text() for p in state.iterdir() if p.is_file()),
                              *(call["input"].decode() for call in runner.calls if call["input"]),
                              *(json.dumps(call["env"] and {k: v for k, v in call["env"].items()
                                                            if k.startswith("GIZMO_ALERT")}) for call in runner.calls)])
        for secret in (good, intruder, expired, good.split(".")[1], PHRASE, "harbor", fixtures.OWNER,
                       "fixture-someone-else", "Bearer", "arguments", "fixture-probe", "fixture-remote-op-watch"):
            self.assertNotIn(secret, everything)


if __name__ == "__main__":
    unittest.main()
