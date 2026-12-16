#!/usr/bin/env python3
"""Deploy each merge to main to the local Gizmo server, and roll back on its own when it goes wrong.

  gizmo_deploy.py deploy [--commit SHA] [--allow-schema-change]   deploy main now (run after merging)
  gizmo_deploy.py deploy --dry-run                                 build and smoke-test only; switch nothing
  gizmo_deploy.py deploy --force                                   deploy even if no runtime file changed
  gizmo_deploy.py check                                            backstop, every 15 minutes: deploy if main
                                                                   moved, and judge the release being watched
  gizmo_deploy.py status                                           what is live and what happened last

A deploy builds the commit from a clean clone of the repository into runtime/releases/gizmo-<sha>, stamps
BUILD.json with the commit, smoke-tests it read-only against the live workspace, takes and verifies a
backup, switches runtime/releases/current, restarts the shared server and checks through its socket that
the new build answers. If that check fails it switches back at once. Once the build answers, the installed
app relay (runtime/bin/gizmo-relay.py) is updated to the release's copy. For WATCH_MINUTES afterwards, `check`
compares failed calls with the two weeks before: a new kind of internal error, or NEW_PROBLEM_LIMIT
failed calls of new kinds, rolls the release back, relay included. A rolled-back commit is never deployed again; the next
merge is. A schema change or a failed backup holds the deploy and notifies instead.

Only commits on origin/main are deployed. Standard library only: it runs from runtime/bin, outside the
release folders, so a bad release cannot break its own rollback.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time

ROOT = Path(os.environ.get("GIZMO_LOCAL_ROOT", "~/.gizmo/local-postgres")).expanduser()
REPOSITORY = os.environ.get("GIZMO_REPOSITORY", "https://github.com/asideofkorn/gizmo.git")
PYTHON = os.environ.get("GIZMO_BUILD_PYTHON", "/opt/homebrew/bin/python3.12")
DSN = "host=/private/tmp/gizmo-pg-socket port=55439 dbname=gizmo_candidate user=gizmo_runtime"
SERVICE = "local.gizmo.mcp"
WATCH_MINUTES = 30
NEW_PROBLEM_LIMIT = 3
BASELINE_DAYS = 14
SCHEMA_FILE = "postgres_schema.sql"
# A merge that changes nothing here (docs, CI, ops scripts installed by hand) is not deployed.
RUNTIME_PATHS = ("src/", "tools/", "pyproject.toml")
KEEP_RELEASES = 10
KEEP_BACKUPS = 10
_FIXES = re.compile(r"(?i)\bproblems?\s+([0-9a-f]{10})\b")


def now():
    return datetime.now(timezone.utc)


def stamp(moment=None):
    return (moment or now()).isoformat(timespec="seconds")


class Deployer:
    """Every outside effect goes through a method, so tests can replace it."""

    def __init__(self, root=ROOT, repository=REPOSITORY, python=PYTHON, clock=now):
        self.root = Path(root)
        self.runtime = self.root / "runtime"
        self.releases = self.runtime / "releases"
        self.folder = self.root / "deploy"
        self.source = self.folder / "source"
        self.repository = repository
        self.python = python
        self.clock = clock
        self.socket = self.root / "run" / "core-write.sock"

    # ---- state and log -------------------------------------------------------------------------------
    def state(self):
        try:
            return json.loads((self.folder / "state.json").read_text())
        except (OSError, ValueError):
            return {"schema": 1, "rejected": []}

    def save(self, state):
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.folder / "state.json.tmp"
        temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, self.folder / "state.json")

    def log(self, event, **fields):
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        row = {"time": stamp(self.clock()), "event": event, **fields}
        with open(self.folder / "deploy-log.jsonl", "a") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
        print(json.dumps(row, sort_keys=True))
        return row

    def notify(self, message):
        subprocess.run(["/usr/bin/osascript", "-e", f'display notification "{message}" with title "Gizmo deploy"'],
                       capture_output=True, check=False)

    @contextmanager
    def locked(self):
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.folder / "deploy.lock", os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # ---- source --------------------------------------------------------------------------------------
    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.source), *args], capture_output=True, text=True,
                              check=True).stdout.strip()

    def fetch_main(self):
        if not (self.source / ".git").is_dir():
            self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            subprocess.run(["git", "clone", "-q", self.repository, str(self.source)], check=True)
        self.git("fetch", "-q", "origin", "main")
        return self.git("rev-parse", "origin/main")

    def on_main(self, commit):
        return subprocess.run(["git", "-C", str(self.source), "merge-base", "--is-ancestor", commit, "origin/main"],
                              capture_output=True).returncode == 0

    def short(self, commit):
        return self.git("rev-parse", "--short=7", commit)

    def changed_paths(self, old, new):
        """Files changed between two commits, or None when that can't be told (then deploy)."""
        try:
            return [p for p in self.git("diff", "--name-only", old, new).splitlines() if p]
        except subprocess.CalledProcessError:
            return None

    def prune(self, protect):
        """Keep the newest KEEP_RELEASES release folders and KEEP_BACKUPS predeploy backups."""
        releases = sorted((p for p in self.releases.iterdir()
                           if p.is_dir() and not p.is_symlink() and p.name not in protect and p.name != "current"),
                          key=lambda p: p.stat().st_mtime, reverse=True)
        backups = sorted((self.root / "backups").glob("predeploy-*"), reverse=True)
        removed = [*releases[max(0, KEEP_RELEASES - len(protect)):], *backups[KEEP_BACKUPS:]]
        for path in removed:
            shutil.rmtree(path)
        return {"releases": sum(1 for p in removed if p.parent == self.releases),
                "backups": sum(1 for p in removed if p.parent != self.releases)}

    def messages(self, old, new):
        if not old:
            return ""
        try:
            return self.git("log", "--format=%B", f"{old}..{new}")
        except subprocess.CalledProcessError:
            return ""  # the live commit is not in this repository's history

    # ---- releases ------------------------------------------------------------------------------------
    def current(self):
        link = self.releases / "current"
        return os.readlink(link) if link.is_symlink() else None

    def runtime_dir(self, release):
        found = sorted((self.releases / release / "venv" / "lib").glob("python3*/site-packages/gizmo_core/runtime"))
        return found[0] if found else None

    def build_label(self, release):
        runtime = self.runtime_dir(release)
        try:
            data = json.loads((runtime / "BUILD.json").read_text())
        except (OSError, TypeError, ValueError):
            return None
        return data.get("version", "") + (f"+{data['source_commit']}" if data.get("source_commit") else "")

    def schema_digest(self, release):
        runtime = self.runtime_dir(release)
        path = runtime / SCHEMA_FILE if runtime else None
        return hashlib.sha256(path.read_bytes()).hexdigest() if path and path.is_file() else None

    def build(self, commit, release):
        """Check out the commit, stamp it, and install it with the live release's pinned dependencies."""
        target = self.releases / release
        if target.exists():
            shutil.rmtree(target)
        self.git("checkout", "-q", "--detach", commit)
        self.git("clean", "-qfdx")
        stamp_path = self.source / "src" / "gizmo_core" / "runtime" / "BUILD.json"
        build = json.loads(stamp_path.read_text())
        build.update(distribution="gizmo", source_commit=self.short(commit), source_dirty=False)
        stamp_path.write_text(json.dumps(build, indent=2, sort_keys=True) + "\n")
        target.mkdir(parents=True, mode=0o700)
        subprocess.run([self.python, "-m", "venv", str(target / "venv")], check=True, capture_output=True)
        pip = [str(target / "venv" / "bin" / "python"), "-m", "pip", "install", "-q"]
        constraints = self.releases / "current" / "constraints.txt"
        if constraints.is_file():
            shutil.copy2(constraints, target / "constraints.txt")
            pip += ["-c", str(target / "constraints.txt")]
        subprocess.run([*pip, f"{self.source}[postgres]"], check=True, capture_output=True)
        shutil.copytree(self.source / "tools", target / "tools", ignore=shutil.ignore_patterns("__pycache__"))
        self.git("checkout", "-q", "--", ".")
        if not constraints.is_file():
            freeze = subprocess.run([str(target / "venv" / "bin" / "python"), "-m", "pip", "freeze",
                                     "--exclude", "gizmo-core"], check=True, capture_output=True, text=True)
            (target / "constraints.txt").write_text(freeze.stdout)

    def identity_cli(self, release):
        """Read-only call with the new release against the live workspace, before anything switches."""
        command = [str(self.releases / release / "venv" / "bin" / "gizmo-core"), "--workspace",
                   str(self.runtime / "profiles" / "operator"), "call", "get_backend_identity"]
        out = subprocess.run(command, capture_output=True, text=True, check=True,
                             env={**os.environ, "GIZMO_POSTGRES_DSN": DSN})
        return json.loads(out.stdout.strip().splitlines()[-1])

    def smoke(self, release, expected_label):
        identity = self.identity_cli(release)
        problems = []
        if identity.get("backend") != "postgresql" or identity.get("workspace") != "personal-local":
            problems.append("wrong backend or workspace")
        if identity.get("core_build") != expected_label:
            problems.append(f"build {identity.get('core_build')} is not {expected_label}")
        return problems

    def backup(self):
        """A verified backup with the live release, before anything changes."""
        destination = self.root / "backups" / f"predeploy-{self.clock().strftime('%Y%m%d-%H%M%S')}"
        live = self.releases / "current" / "venv" / "bin"
        subprocess.run([str(live / "gizmo-core-postgres"), "--root", str(self.runtime / "profiles" / "operator"),
                        "backup", str(destination)], check=True, capture_output=True,
                       env={**os.environ, "GIZMO_POSTGRES_DSN": DSN})
        manifest = json.loads((destination / "manifest.json").read_text())
        digest = hashlib.sha256((destination / "database.json").read_bytes()).hexdigest()
        if digest != manifest["database_sha256"]:
            raise ValueError("backup hash mismatch")
        return destination.name

    def switch(self, release):
        temporary = self.releases / "current.next"
        if temporary.is_symlink() or temporary.exists():
            temporary.unlink()
        os.symlink(release, temporary)
        os.replace(temporary, self.releases / "current")  # rename(2) replaces the link itself, atomically

    def restart(self):
        subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{SERVICE}"], check=True,
                       capture_output=True)

    def served_build(self, timeout=45.0):
        """Ask the shared server, through its socket, which build answers; None if it doesn't."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                return _socket_identity(self.socket).get("core_build")
            except (OSError, ValueError, KeyError):
                time.sleep(1)
        return None

    def refresh_self(self, release):
        """Run the deployer from the release that is now live, next time."""
        new = self.releases / release / "tools" / "gizmo_deploy.py"
        installed = self.runtime / "bin" / "gizmo-deploy.py"
        if new.is_file() and installed.parent.is_dir() and (not installed.is_file()
                                                            or new.read_bytes() != installed.read_bytes()):
            temporary = installed.with_suffix(".py.new")
            shutil.copy2(new, temporary)
            os.chmod(temporary, 0o700)
            os.replace(temporary, installed)

    def refresh_relay(self, release):
        """Make the installed app relay match the release. Running relays restart themselves into it.

        Returns "updated", "unchanged", "not_installed" (no relay here, or none in the release) or "failed".
        A failure keeps the installed relay and never fails the deploy: an older relay still works."""
        runtime = self.runtime_dir(release)
        new = runtime / "gizmo_relay.py" if runtime else None
        installed = self.runtime / "bin" / "gizmo-relay.py"
        if new is None or not new.is_file() or not installed.is_file():
            return "not_installed"
        temporary = installed.with_suffix(".py.new")
        try:
            if new.read_bytes() == installed.read_bytes():
                return "unchanged"
            # Every app connects through this file, so check that it starts before replacing it.
            subprocess.run([sys.executable, "-I", str(new), "--help"], check=True, capture_output=True, timeout=30)
            shutil.copy2(installed, installed.with_suffix(".py.prev"))
            shutil.copyfile(new, temporary)
            os.chmod(temporary, 0o700)
            os.replace(temporary, installed)
        except (OSError, subprocess.SubprocessError):
            temporary.unlink(missing_ok=True)
            self.notify("The app relay could not be updated; the installed one was kept")
            return "failed"
        return "updated"

    # ---- problems ------------------------------------------------------------------------------------
    def problem_rows(self):
        for path in sorted(self.runtime.glob("profiles/*/telemetry/problems-*.jsonl")):
            try:
                lines = path.read_text().splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("ts") and row.get("tool"):
                    yield row

    def problems_module(self, release):
        sys.path.insert(0, str(self.releases / release / "tools"))
        try:
            import gizmo_problems
            return gizmo_problems
        finally:
            sys.path.pop(0)

    def mark_fixed(self, release, old, new):
        signatures = sorted(set(_FIXES.findall(self.messages(old, new))))
        if not signatures:
            return []
        problems = self.problems_module(release)
        marked = []
        for sig in signatures:
            try:
                problems.mark(sig, "fixed", f"deployed {self.short(new)}", root=self.root)
                marked.append(sig)
            except ValueError:
                pass
        return marked

    def verdict(self, release, deployed_at):
        """Rollback reason if failed calls since the deploy show new kinds of failure, else None."""
        signature = self.problems_module(release).signature
        since = datetime.fromisoformat(deployed_at)
        baseline_start = since - timedelta(days=BASELINE_DAYS)
        known, fresh = set(), []
        for row in self.problem_rows():
            try:
                at = datetime.fromisoformat(row["ts"])
            except ValueError:
                continue
            if at >= since:
                fresh.append(row)
            elif at >= baseline_start:
                known.add(signature(row))
        new = [row for row in fresh if signature(row) not in known]
        internal = [row for row in new if row.get("error_category") == "internal"]
        if internal:
            return f"new internal error in {internal[0].get('tool')}"
        if len(new) >= NEW_PROBLEM_LIMIT:
            return f"{len(new)} failed calls of new kinds"
        return None


def _socket_identity(path):
    """initialize, initialized, then tools/call get_backend_identity over the shared server's socket."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(20)
        conn.connect(str(path))
        reader = conn.makefile("r")
        def send(message):
            conn.sendall((json.dumps(message) + "\n").encode())
        def answer(request_id):
            for line in reader:
                message = json.loads(line)
                if message.get("id") == request_id:
                    if "error" in message:
                        raise ValueError(message["error"])
                    return message["result"]
            raise OSError("connection closed")
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "gizmo-deploy", "version": "1"}}})
        answer(1)
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": "get_backend_identity", "arguments": {}}})
        result = answer(2)
        if result.get("isError"):
            raise ValueError("identity call failed")
        return result["structuredContent"]


def deploy(d, commit=None, allow_schema_change=False, dry_run=False, force=False):
    """Deploy one commit on main. Returns the log row of the outcome."""
    with d.locked() as held:
        if not held:
            return d.log("busy")
        main = d.fetch_main()
        commit = d.git("rev-parse", commit) if commit else main
        if not d.on_main(commit):
            return d.log("refused", commit=commit, reason="not on origin/main")
        state = d.state()
        sha = d.short(commit)
        release = f"gizmo-{sha}"
        previous = d.current()
        if previous == release and not dry_run:
            return d.log("up_to_date", release=release)
        live = state.get("live") or {}
        if not (dry_run or force) and live.get("commit_full") and live.get("release") == previous:
            changed = d.changed_paths(live["commit_full"], commit)
            if changed is not None and not any(p.startswith(RUNTIME_PATHS) for p in changed):
                state["considered"] = sha
                d.save(state)
                return d.log("skipped_no_runtime_change", commit=sha, live=live.get("commit"), changed=len(changed))
        if dry_run:
            release = f"dryrun-{sha}"
        try:
            d.build(commit, release)
        except subprocess.CalledProcessError as exc:
            d.notify(f"Build of {sha} failed")
            detail = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else str(exc.stderr or "")
            return d.log("build_failed", commit=sha, detail=detail[-400:])
        version = json.loads((d.runtime_dir(release) / "BUILD.json").read_text())["version"]
        label = f"{version}+{sha}"
        schema_changed = bool(previous) and d.schema_digest(previous) != d.schema_digest(release)
        if dry_run:
            try:
                failures = d.smoke(release, label)
            except (subprocess.CalledProcessError, ValueError, IndexError) as exc:
                failures = [f"smoke test failed: {type(exc).__name__}"]
            shutil.rmtree(d.releases / release, ignore_errors=True)
            return d.log("dry_run", commit=sha, schema_changed=schema_changed, smoke_problems=failures)
        if schema_changed and not allow_schema_change:
            state.update(held={"commit": sha, "reason": "schema change", "at": stamp(d.clock())})
            d.save(state)
            d.notify(f"{sha} changes the database schema; deploy held for review")
            return d.log("held", commit=sha, reason="schema change")
        try:
            failures = d.smoke(release, label)
        except (subprocess.CalledProcessError, ValueError, IndexError) as exc:
            failures = [f"smoke test failed: {type(exc).__name__}"]
        if failures:
            state["rejected"] = sorted(set(state.get("rejected", [])) | {sha})
            d.save(state)
            d.notify(f"{sha} failed its smoke test; not deployed")
            return d.log("smoke_failed", commit=sha, problems=failures)
        try:
            backup = d.backup()
        except (subprocess.CalledProcessError, OSError, ValueError, KeyError) as exc:
            state.update(held={"commit": sha, "reason": f"backup failed: {type(exc).__name__}", "at": stamp(d.clock())})
            d.save(state)
            d.notify("Backup before deploy failed; deploy held")
            return d.log("held", commit=sha, reason="backup failed")
        d.switch(release)
        d.restart()
        served = d.served_build()
        if served != label:
            rolled = roll_back(d, state, release, previous, f"health check: serving {served}, expected {label}")
            return rolled
        deployed_at = stamp(d.clock())
        old_commit = state.get("live", {}).get("commit_full")
        state["previous_live"] = state.get("live") or {"release": previous}
        state.update(live={"release": release, "commit": sha, "commit_full": commit, "deployed_at": deployed_at,
                           "previous": previous, "backup": backup,
                           "watch_until": stamp(datetime.fromisoformat(deployed_at) + timedelta(minutes=WATCH_MINUTES))})
        state.pop("held", None)
        d.save(state)
        marked = d.mark_fixed(release, old_commit, commit)
        d.refresh_self(release)
        relay = d.refresh_relay(release)
        pruned = d.prune({release, previous} - {None})
        return d.log("deployed", release=release, previous=previous, backup=backup, marked_fixed=marked,
                     pruned=pruned, relay=relay)


def roll_back(d, state, release, previous, reason):
    sha = release.removeprefix("gizmo-")
    state["rejected"] = sorted(set(state.get("rejected", [])) | {sha})
    if previous:
        d.switch(previous)
        d.restart()
        served = d.served_build()
        restored = dict(state.get("previous_live") or {})
        restored.pop("watch_until", None)
        state["live"] = {**restored, "release": previous, "restored_at": stamp(d.clock())}
        relay = d.refresh_relay(previous)
    else:
        served = relay = None
    d.save(state)
    d.notify(f"Rolled back {sha}: {reason}")
    return d.log("rolled_back", release=release, to=previous, reason=reason, now_serving=served,
                 relay=relay)


def check(d):
    """Backstop: judge the release being watched, then deploy main if it moved."""
    state = d.state()
    live = state.get("live") or {}
    if live.get("watch_until") and d.current() == live.get("release"):
        reason = d.verdict(live["release"], live["deployed_at"])
        if reason:
            with d.locked() as held:
                if not held:
                    return d.log("busy")
                return roll_back(d, state, live["release"], live.get("previous"), reason)
        elif d.clock() >= datetime.fromisoformat(live["watch_until"]):
            live.pop("watch_until")
            live["stable_at"] = stamp(d.clock())
            state["live"] = live
            d.save(state)
            d.log("stable", release=live["release"])
    main = d.fetch_main()
    sha = d.short(main)
    if f"gizmo-{sha}" == d.current() or state.get("considered") == sha:
        return {"event": "up_to_date"}
    if sha in state.get("rejected", []):
        return {"event": "skipped_rejected", "commit": sha}
    if (state.get("held") or {}).get("commit") == sha and state["held"]["reason"] == "schema change":
        return {"event": "still_held", "commit": sha}
    return deploy(d)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("deploy")
    run.add_argument("--commit")
    run.add_argument("--force", action="store_true", help="Deploy even if no runtime file changed.")
    run.add_argument("--dry-run", action="store_true", help="Build and smoke-test against the live workspace; "
                     "switch nothing.")
    run.add_argument("--allow-schema-change", action="store_true",
                     help="Deploy a schema change after you have reviewed it and any migration it needs.")
    sub.add_parser("check")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    d = Deployer()
    if args.command == "deploy":
        row = deploy(d, args.commit, args.allow_schema_change, args.dry_run, args.force)
        return 0 if row["event"] in {"deployed", "up_to_date", "skipped_no_runtime_change"} or (row["event"] == "dry_run"
                                                                   and not row["smoke_problems"]) else 1
    if args.command == "check":
        check(d)
        return 0
    print(json.dumps({"current": d.current(), **d.state()}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
