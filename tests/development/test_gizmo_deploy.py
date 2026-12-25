"""Deploy, rollback, holds and the watch window, with every outside effect replaced by a fake."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import gizmo_deploy
import gizmo_problems

T0 = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
SCHEMA = "create table one();"


class FakeDeployer(gizmo_deploy.Deployer):
    def __init__(self, root):
        super().__init__(root=root)
        self.now = T0
        self.clock = lambda: self.now
        self.main = "a" * 40
        self.commits_on_main = {self.main}
        self.schema = {}             # release -> schema text for builds
        self.smoke_failures = []
        self.backup_fails = False
        self.serve = None            # build label the socket reports after a restart; None = what's current
        self.restarts = 0
        self.notes = []
        self.history = ""
        self.changes = ["src/gizmo_core/runtime/core.py"]
        self.relays = {}             # release -> relay source for builds

    def changed_paths(self, old, new):
        return list(self.changes)

    def fetch_main(self):
        return self.main

    def on_main(self, commit):
        return commit in self.commits_on_main

    def git(self, *args):
        if args[0] == "rev-parse":
            return args[-1]
        raise AssertionError(args)

    def short(self, commit):
        return commit[:7]

    def messages(self, old, new):
        return self.history

    def build(self, commit, release):
        runtime = self.releases / release / "venv" / "lib" / "python3.12" / "site-packages" / "gizmo_core" / "runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / "BUILD.json").write_text(json.dumps({"version": "0.9.0", "source_commit": commit[:7]}))
        (runtime / gizmo_deploy.SCHEMA_FILE).write_text(self.schema.get(release, SCHEMA))
        if release in self.relays:
            (runtime / "gizmo_relay.py").write_text(self.relays[release])

    def smoke(self, release, expected_label):
        return list(self.smoke_failures)

    def backup(self):
        if self.backup_fails:
            raise subprocess.CalledProcessError(1, ["backup"])
        return "predeploy-x"

    def restart(self):
        self.restarts += 1

    def served_build(self, timeout=0):
        return self.serve or self.build_label(self.current())

    def notify(self, message):
        self.notes.append(message)

    def problems_module(self, release):
        return gizmo_problems

    def refresh_self(self, release):
        pass

    def log(self, event, **fields):
        self.folder.mkdir(parents=True, exist_ok=True)
        return {"event": event, **fields}


class DeployTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.d = FakeDeployer(self.root)
        self.d.build("0" * 40, "gizmo-0000000")
        self.d.switch("gizmo-0000000")

    def problem(self, minutes, message, category="ValueError", tool="get_context"):
        folder = self.root / "runtime" / "profiles" / "operator" / "telemetry"
        folder.mkdir(parents=True, exist_ok=True)
        row = {"ts": (T0 + timedelta(minutes=minutes)).isoformat(), "tool": tool, "error_category": category,
               "message": message, "outcome": "error"}
        with open(folder / "problems-2026-12.jsonl", "a") as handle:
            handle.write(json.dumps(row) + "\n")

    def test_deploys_main_and_starts_watching(self):
        row = gizmo_deploy.deploy(self.d)
        self.assertEqual(row["event"], "deployed")
        self.assertEqual(self.d.current(), "gizmo-aaaaaaa")
        live = self.d.state()["live"]
        self.assertEqual((live["previous"], live["backup"]), ("gizmo-0000000", "predeploy-x"))
        self.assertEqual(live["watch_until"], (T0 + timedelta(minutes=30)).isoformat(timespec="seconds"))
        self.assertEqual(gizmo_deploy.deploy(self.d)["event"], "up_to_date")

    def test_refuses_a_commit_that_is_not_on_main(self):
        row = gizmo_deploy.deploy(self.d, commit="b" * 40)
        self.assertEqual(row["event"], "refused")
        self.assertEqual(self.d.current(), "gizmo-0000000")

    def test_failed_health_check_switches_back_and_rejects_the_commit(self):
        self.d.serve = "0.9.0+broken"
        row = gizmo_deploy.deploy(self.d)
        self.assertEqual(row["event"], "rolled_back")
        self.assertEqual(self.d.current(), "gizmo-0000000")
        self.assertEqual(self.d.restarts, 2)
        self.assertIn("aaaaaaa", self.d.state()["rejected"])
        self.d.serve = None
        self.assertEqual(gizmo_deploy.check(self.d)["event"], "skipped_rejected")
        self.d.main = "c" * 40
        self.d.commits_on_main.add(self.d.main)
        self.assertEqual(gizmo_deploy.check(self.d)["event"], "deployed")

    def test_schema_change_is_held_until_allowed(self):
        self.d.schema["gizmo-aaaaaaa"] = "create table two();"
        self.assertEqual(gizmo_deploy.deploy(self.d)["event"], "held")
        self.assertEqual(self.d.current(), "gizmo-0000000")
        self.assertEqual(gizmo_deploy.check(self.d)["event"], "still_held")
        self.assertEqual(gizmo_deploy.deploy(self.d, allow_schema_change=True)["event"], "deployed")
        self.assertNotIn("held", self.d.state())

    def test_failed_backup_or_smoke_test_changes_nothing(self):
        self.d.backup_fails = True
        self.assertEqual(gizmo_deploy.deploy(self.d)["event"], "held")
        self.assertEqual((self.d.current(), self.d.restarts), ("gizmo-0000000", 0))
        self.d.backup_fails = False
        self.d.smoke_failures = ["wrong backend or workspace"]
        self.assertEqual(gizmo_deploy.deploy(self.d)["event"], "smoke_failed")
        self.assertEqual((self.d.current(), self.d.restarts), ("gizmo-0000000", 0))

    def test_new_internal_error_during_the_watch_rolls_back(self):
        self.problem(-60 * 24, "Known old failure")
        gizmo_deploy.deploy(self.d)
        self.problem(5, "Known old failure")
        self.d.now = T0 + timedelta(minutes=10)
        self.assertEqual(gizmo_deploy.check(self.d)["event"], "up_to_date")
        self.problem(12, "Something new broke", category="internal", tool="capture_input")
        row = gizmo_deploy.check(self.d)
        self.assertEqual(row["event"], "rolled_back")
        self.assertIn("internal", row["reason"])
        self.assertEqual(self.d.current(), "gizmo-0000000")

    def test_several_new_failures_roll_back_and_a_quiet_watch_becomes_stable(self):
        gizmo_deploy.deploy(self.d)
        for minute in (1, 2):
            self.problem(minute, f"New refusal {minute}x")
        self.d.now = T0 + timedelta(minutes=31)
        self.assertEqual(gizmo_deploy.check(self.d)["event"], "up_to_date")
        self.assertIn("stable_at", self.d.state()["live"])
        self.assertNotIn("watch_until", self.d.state()["live"])

        self.d.main = "c" * 40
        self.d.commits_on_main.add(self.d.main)
        self.d.now = T0 + timedelta(hours=1)
        gizmo_deploy.check(self.d)
        for minute in (61, 62, 63):
            self.problem(minute, f"Brand new message {'abc'[minute - 61]}")
        self.assertEqual(gizmo_deploy.check(self.d)["event"], "rolled_back")
        self.assertEqual(self.d.current(), "gizmo-aaaaaaa")

    def test_deploy_marks_problems_its_commits_fixed(self):
        self.problem(-5, "Supply at least one field to correct.")
        sig = gizmo_problems.problems(self.root, days=0, include_closed=True)[0]["signature"]
        self.d.history = f"Fix correct_record refusal\n\nFixes problem {sig}.\nAlso problem 0123456789."
        row = gizmo_deploy.deploy(self.d)
        self.assertEqual(row["marked_fixed"], [sig])
        self.assertEqual(gizmo_problems.load_state(self.root)["problems"][sig]["status"], "fixed")

    def test_dry_run_builds_and_smoke_tests_but_switches_nothing(self):
        self.d.schema["dryrun-aaaaaaa"] = "create table two();"
        row = gizmo_deploy.deploy(self.d, dry_run=True)
        self.assertEqual((row["event"], row["schema_changed"], row["smoke_problems"]), ("dry_run", True, []))
        self.assertEqual((self.d.current(), self.d.restarts), ("gizmo-0000000", 0))
        self.assertFalse((self.d.releases / "dryrun-aaaaaaa").exists())

    def test_merges_that_change_no_runtime_file_are_not_deployed(self):
        gizmo_deploy.deploy(self.d)
        self.d.main = "c" * 40
        self.d.commits_on_main.add(self.d.main)
        self.d.changes = ["README.md", ".github/workflows/test.yml", "ops/install.sh"]
        self.assertEqual(gizmo_deploy.check(self.d)["event"], "skipped_no_runtime_change")
        self.assertEqual((self.d.current(), self.d.restarts), ("gizmo-aaaaaaa", 1))
        self.assertEqual(gizmo_deploy.check(self.d)["event"], "up_to_date")
        self.assertEqual(gizmo_deploy.deploy(self.d, force=True)["event"], "deployed")
        self.assertEqual(self.d.current(), "gizmo-ccccccc")
        self.d.main = "d" * 40
        self.d.commits_on_main.add(self.d.main)
        self.d.changes = ["docs/EVOLUTION.md", "tools/gizmo_problems.py"]
        self.assertEqual(gizmo_deploy.check(self.d)["event"], "deployed")

    def test_old_releases_and_backups_are_pruned_but_never_live_or_previous(self):
        import os, time
        for i in range(14):
            folder = self.d.releases / f"old-{i:02d}"
            folder.mkdir(parents=True)
            os.utime(folder, (time.time() - 1000 + i, time.time() - 1000 + i))
        old = self.d.releases / "gizmo-0000000"
        os.utime(old, (time.time() - 5000, time.time() - 5000))
        backups = self.root / "backups"
        for i in range(12):
            (backups / f"predeploy-2026120{i % 9}-{i:06d}").mkdir(parents=True)
        (backups / "nightly-20261201-000000").mkdir()
        row = gizmo_deploy.deploy(self.d)
        self.assertEqual(row["pruned"], {"releases": 6, "backups": 2})
        left = {p.name for p in self.d.releases.iterdir() if p.name != "current"}
        self.assertEqual(len(left), 10)
        self.assertTrue({"gizmo-aaaaaaa", "gizmo-0000000"} <= left)
        self.assertEqual(len(list(backups.glob("predeploy-*"))), 10)
        self.assertTrue((backups / "nightly-20261201-000000").exists())

    def install_relay(self, new):
        """A live release and an installed relay that match, and a new release with its own relay."""
        self.d.relays = {"gizmo-0000000": "# old relay\n", "gizmo-aaaaaaa": new}
        self.d.build("0" * 40, "gizmo-0000000")
        relay = self.root / "runtime" / "bin" / "gizmo-relay.py"
        relay.parent.mkdir(parents=True)
        relay.write_text("# old relay\n")
        return relay

    def test_deploy_updates_the_installed_relay_and_rollback_restores_it(self):
        relay = self.install_relay("# new relay\n")
        self.assertEqual(gizmo_deploy.deploy(self.d)["relay"], "updated")
        self.assertEqual(relay.read_text(), "# new relay\n")
        self.assertEqual(relay.stat().st_mode & 0o777, 0o700)
        self.assertEqual(relay.with_suffix(".py.prev").read_text(), "# old relay\n")
        self.assertFalse(relay.with_suffix(".py.new").exists())
        self.assertEqual(self.d.refresh_relay("gizmo-aaaaaaa"), "unchanged")
        self.problem(5, "Something new broke", category="internal")
        self.d.now = T0 + timedelta(minutes=10)
        row = gizmo_deploy.check(self.d)
        self.assertEqual((row["event"], row["relay"]), ("rolled_back", "updated"))
        self.assertEqual(relay.read_text(), "# old relay\n")

    def test_a_relay_that_does_not_start_is_not_installed(self):
        for broken in ("def broken(:\n", "import no_such_module_here\n"):
            with self.subTest(broken):
                self.setUp()
                relay = self.install_relay(broken)
                row = gizmo_deploy.deploy(self.d)
                self.assertEqual((row["event"], row["relay"]), ("deployed", "failed"))
                self.assertEqual(relay.read_text(), "# old relay\n")
                self.assertEqual(len(self.d.notes), 1)

    def test_the_relay_is_untouched_by_a_failed_health_check_and_never_newly_installed(self):
        relay = self.install_relay("# new relay\n")
        self.d.serve = "0.9.0+broken"
        row = gizmo_deploy.deploy(self.d)
        self.assertEqual((row["event"], row["relay"]), ("rolled_back", "unchanged"))
        self.assertEqual(relay.read_text(), "# old relay\n")
        relay.unlink()
        self.assertEqual(self.d.refresh_relay("gizmo-aaaaaaa"), "not_installed")
        self.assertFalse(relay.exists())

    def test_the_shipped_relay_passes_the_start_check(self):
        relay = self.install_relay((Path(gizmo_deploy.__file__).parents[1] / "src" / "gizmo_core" / "runtime"
                                    / "gizmo_relay.py").read_text())
        self.assertEqual(gizmo_deploy.deploy(self.d)["relay"], "updated")
        self.assertIn("--socket", relay.read_text())

    def test_a_second_deploy_waits_for_the_first(self):
        with self.d.locked():
            self.assertEqual(gizmo_deploy.deploy(self.d)["event"], "busy")


class SocketIdentityTests(unittest.TestCase):
    def test_reads_the_build_from_a_line_protocol_server(self):
        import socket
        import threading
        with TemporaryDirectory() as folder:
            path = os.path.join(folder, "s.sock")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(1)

            def answer():
                conn, _ = server.accept()
                reader = conn.makefile("r")
                for line in reader:
                    message = json.loads(line)
                    if message.get("method") == "initialize":
                        reply = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "x", "version": "1"}}
                    elif message.get("method") == "tools/call":
                        reply = {"isError": False, "content": [], "structuredContent": {"core_build": "0.9.0+abc1234"}}
                    else:
                        continue
                    conn.sendall((json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": reply}) + "\n").encode())
                conn.close()
            thread = threading.Thread(target=answer, daemon=True)
            thread.start()
            self.assertEqual(gizmo_deploy._socket_identity(path)["core_build"], "0.9.0+abc1234")
            server.close()


class ServiceFileTests(unittest.TestCase):
    def test_service_files_are_well_formed(self):
        """plutil accepts '--' inside an XML comment; Python's plistlib and other parsers refuse the whole file."""
        import plistlib
        files = sorted((Path(__file__).resolve().parents[2] / "ops").glob("*.plist"))
        self.assertTrue(files)
        for path in files:
            with self.subTest(path.name), path.open("rb") as stream:
                self.assertEqual(plistlib.load(stream)["Label"], path.stem)

    def test_services_that_answer_calls_are_not_throttled(self):
        """launchd runs a job without ProcessType below ordinary programs, so a busy Mac starves it."""
        import plistlib
        ops = Path(__file__).resolve().parents[2] / "ops"
        interactive = set()
        for path in ops.glob("*.plist"):
            with path.open("rb") as stream:
                if plistlib.load(stream).get("ProcessType") == "Interactive":
                    interactive.add(path.stem)
        # Scheduled jobs (backups, deploys, reviews) stay below what the user is waiting for.
        self.assertEqual(interactive, {"local.gizmo.mcp", "local.gizmo.postgres"})


if __name__ == "__main__":
    unittest.main()
