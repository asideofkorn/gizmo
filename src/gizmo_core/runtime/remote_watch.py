"""Watch serve-http's audit file and alert on unexpected remote access (gizmo-core-watch).

Run it as a different OS user from the server, in a group that can read the --audit-log file. It only
reads that file: it copies each complete line into its own state folder, which the server's user can't
change, and alerts through an operator-supplied command. It never opens the workspace or talks to the
server. Alerts and summaries say what happened (a kind, counts, a client ID, an address), never what a
token, an argument or a record contains: the audit lines don't hold any.

Immediate alerts: a genuine token for the wrong subject or client; an accepted token from outside the
expected networks; a burst of reads or withdrawals; a flood of rejected requests; the audit file going
silent, shrinking or being rewritten; a server that stopped and stays stopped (its user can write a stop
line too, so one never silences the checks); a line the server never writes; a change in
what the tunnel publishes. The server's user controls every byte of the audit file, so no line or file may
stop the watcher: _checked keeps only fields of the expected shape. An
expired token alone never alerts. A daily summary follows each UTC day. What the watcher keeps is in one file a
day, limited in size and number. Repeated alerts of one kind
are grouped, failed deliveries are retried until one works, and every attempt is recorded. An optional close command
runs on the most serious alerts. Everything the watcher needs to carry on (what it has read, recent
counts, grouped alerts, pending deliveries) is kept in its state folder, so restarts and run --once
behave like one long run.
"""
import argparse
from collections import Counter, defaultdict, deque
from datetime import date, datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import calllog


WITHDRAW_TOOLS = {"withdraw_input", "withdraw_record"}
# The call log doesn't list these; everything else counts as a read.
WRITE_TOOLS = calllog.WRITE_TOOLS | {"capture_image", "create_upload_link", "update_upload"}
IDENTITY_REASONS = {"wrong_subject", "wrong_client"}  # only reached past the signature, issuer, audience and expiry
LIVE_EVENTS = {"start", "heartbeat", "remote_request", "remote_other_path"}
DEFAULTS = {
    "poll_seconds": 2,
    "reads": {"count": 150, "minutes": 10},
    "withdrawals": {"count": 5, "minutes": 60},
    "rejections": {"count": 30, "minutes": 5},
    "silence_minutes": 10,  # of time this computer was awake; the server writes a heartbeat a minute
    "tunnel_minutes": 5,
    "group_minutes": 15,
    "retry_attempts": 5,
    "retry_seconds": 60,
    "retry_later_minutes": 10,  # after retry_attempts, how often an undelivered alert is tried again
    "command_timeout_seconds": 30,
    "close_on": ["token_wrong_identity", "unexpected_network", "tunnel_changed"],
    "close_again_minutes": 60,  # after a close that worked, how long before another alert may close again
    "keep_days": 90,  # how many daily files of each kind stay in the state folder
    "day_megabytes": 64,  # the most one of them may hold; more audit lines are still checked, but not copied
    "verify_minutes": 5,  # how often a large audit log is compared in full; a small one is at every pass
}
SEVERITY = {
    "token_wrong_identity": "critical", "unexpected_network": "critical", "withdrawal_burst": "critical",
    "audit_log_shrank": "critical", "audit_log_rewritten": "critical", "tunnel_changed": "critical",
    "audit_copy_full": "critical", "audit_log_unreadable": "critical", "audit_log_malformed": "critical", "caller_unknown": "warning",
    "read_burst": "warning", "rejection_flood": "warning", "audit_log_stopped": "warning",
    "server_stopped": "warning",
    "tunnel_check_failed": "warning", "endpoint_closed": "critical", "endpoint_close_failed": "critical",
    "daily_summary": "info", "test": "info",
}
TEXT = {
    "token_wrong_identity": "A correctly signed, unexpired token for the wrong {reason} reached Gizmo and was refused.",
    "unexpected_network": "An accepted token was used from {remote_addr}, outside the expected networks.",
    "caller_unknown": "An accepted token was used, but the audit log has no caller address to check against the "
                      "expected networks. Check --trusted-proxy-header.",
    "audit_log_unreadable": "The watcher can't read the audit log, so it can't see what reaches Gizmo.",
    "audit_log_malformed": "The audit log gained lines the server never writes ({count}). It may have been tampered with.",
    "audit_copy_full": "The watcher's copy of today's audit lines is full ({megabytes} MB). More lines today are checked, "
                       "but not kept.",
    "read_burst": "{count} reads within {minutes} minutes, above the limit.",
    "withdrawal_burst": "{count} withdrawals within {minutes} minutes, above the limit.",
    "rejection_flood": "{count} rejected requests within {minutes} minutes, above the limit.",
    "audit_log_stopped": "The audit log has had no lines for {minutes} minutes while the server runs.",
    "server_stopped": "The audit log says the server stopped, and it has had no lines for {minutes} minutes since.",
    "audit_log_shrank": "The audit log shrank.",
    "audit_log_rewritten": "The audit log was removed, replaced or rewritten.",
    "tunnel_changed": "What the tunnel publishes has changed.",
    "tunnel_check_failed": "The tunnel check command failed.",
    "endpoint_closed": "The close command ran after a {trigger} alert.",
    "endpoint_close_failed": "The close command failed after a {trigger} alert.",
    "daily_summary": "Gizmo remote access on {day}: {accepted} accepted calls, {rejected} rejected requests, "
                     "{other_paths} requests to other paths.",
    "test": "Test alert from gizmo-core-watch: delivery works.",
}
SETTINGS = {*DEFAULTS, "audit_log", "state_dir", "alert_command", "close_command", "tunnel_command", "expected_networks"}
HEAD_BYTES = 4096
FULL_CHECK_BYTES = 4 * 1024 * 1024
CLOCK_SLACK = timedelta(seconds=60)
MAX_PASS_BYTES = 16 * 1024 * 1024  # read per pass; the next pass carries on from there
MAX_TEXT = 200
MAX_KEEP_DAYS = 36500
SUMMARY_NAMES = 50  # different clients, tools or reasons counted by name in a summary; the rest are "other"
HELD_DETAILS = 5  # different alerts named in one grouped message
TEXT_FIELDS = ("event", "reason", "outcome", "method", "tool", "client_id", "http_method")
COUNT_FIELDS = ("unverified_left_out", "other_left_out")


def _now():
    return datetime.now(timezone.utc)


def _stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _time(text):
    """A UTC time written by _stamp or isoformat, or None."""
    try:
        parsed = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _checked(raw):
    """(line, whether the server could have written it). The line has only fields of the expected type, so
    nothing read from the audit file can stop the watcher; a field of the wrong shape is dropped."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None, False
    if not isinstance(data, dict):
        return None, False
    line, sound = {}, isinstance(data.get("event"), str)
    for name in TEXT_FIELDS:
        value = data.get(name)
        if isinstance(value, str) and len(value) <= MAX_TEXT:
            line[name] = value
        elif value is not None:
            sound = False
    for name in COUNT_FIELDS:
        value = data.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**9:
            line[name] = value
        elif value is not None:
            sound = False
    if data.get("ts") is not None:
        if isinstance(data["ts"], str) and len(data["ts"]) <= MAX_TEXT and _time(data["ts"]):
            line["ts"] = data["ts"]
        else:
            sound = False
    if data.get("remote_addr") is not None:
        try:
            if not isinstance(data["remote_addr"], str) or "%" in data["remote_addr"]:
                raise ValueError
            address = ipaddress.ip_address(data["remote_addr"])
            line["remote_addr"] = str(getattr(address, "ipv4_mapped", None) or address)
        except ValueError:
            sound = False
    return line, sound


def _name(counted, name):
    """The key to count name under: the server's user could otherwise invent names without end."""
    name = name or "unknown"
    return name if name in counted or len(counted) < SUMMARY_NAMES else "other"


def _positive(value, name, whole=False):
    if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)) or not 0 < value < 10**6:
        raise ValueError(f"{name} must be a {'whole ' if whole else ''}number above 0.")


def load_config(path):
    """The operator's JSON configuration merged over DEFAULTS, validated."""
    try:
        data = json.loads(Path(path).expanduser().read_text())
    except (OSError, ValueError):
        raise ValueError("The watcher configuration must be a readable JSON file.") from None
    if not isinstance(data, dict):
        raise ValueError("The watcher configuration must be a JSON object.")
    # A misspelled setting would otherwise leave its check off without a word.
    unknown = sorted(set(data) - SETTINGS)
    if unknown:
        raise ValueError(f"Unknown settings in the watcher configuration: {', '.join(unknown)}. "
                         f"Known ones: {', '.join(sorted(SETTINGS))}.")
    config = {**DEFAULTS, **data}
    for name in ("reads", "withdrawals", "rejections"):
        limit = data.get(name)
        if limit is not None and not isinstance(limit, dict):
            raise ValueError(f"{name} must look like {{\"count\": 5, \"minutes\": 60}}.")
        if set(limit or {}) - {"count", "minutes"}:
            raise ValueError(f"{name} takes only count and minutes.")
        config[name] = {**DEFAULTS[name], **(limit or {})}
        _positive(config[name]["count"], f"{name}.count", whole=True)
        _positive(config[name]["minutes"], f"{name}.minutes")
    for name, default in DEFAULTS.items():
        if isinstance(default, int):
            _positive(config[name], name, whole=name in ("retry_attempts", "keep_days"))
    if config["keep_days"] > MAX_KEEP_DAYS:
        raise ValueError(f"keep_days can be at most {MAX_KEEP_DAYS}.")
    allowed = set(SEVERITY) - {"endpoint_closed", "endpoint_close_failed", "daily_summary", "test"}
    if not isinstance(config["close_on"], list) or not all(isinstance(k, str) and k in allowed for k in config["close_on"]):
        raise ValueError(f"close_on must be a list of alerts from: {', '.join(sorted(allowed))}.")
    for name in ("audit_log", "state_dir"):
        if not isinstance(config.get(name), str) or not config[name]:
            raise ValueError(f"Name {name} in the watcher configuration.")
    for name in ("alert_command", "close_command", "tunnel_command"):
        value = config.get(name)
        if value is not None and not (isinstance(value, list) and value and all(isinstance(v, str) for v in value)):
            raise ValueError(f"{name} must be a list of program and arguments, run without a shell.")
    if not config.get("alert_command"):
        raise ValueError("Name an alert_command: the program that delivers alerts to you.")
    networks = config.get("expected_networks")
    try:
        # ip_network also takes numbers, and an empty string would leave the check off.
        if networks is not None and not (isinstance(networks, list) and all(isinstance(n, str) for n in networks)):
            raise ValueError
        config["networks"] = [ipaddress.ip_network(n, strict=False) for n in networks or []]
    except ValueError:
        raise ValueError("expected_networks must be a list of networks such as 192.0.2.0/24.") from None
    return config


def check_separation(config, uid=None, known=False):
    """Refuse to run as the server's user, or with a state folder others could read or change. known says the watcher
    has read this log before: then a missing log is for it to report, not a reason to refuse."""
    uid = os.geteuid() if uid is None else uid
    check_state_dir(config, uid)
    try:
        info = os.lstat(Path(config["audit_log"]).expanduser())
    except OSError:
        if known:
            return
        raise ValueError("The audit log can't be read; start serve-http with --audit-log first.") from None
    if stat.S_ISLNK(info.st_mode):
        if known:
            return
        raise ValueError("audit_log must name the file itself, not a link to it.")
    if info.st_uid == uid:
        raise PermissionError("Run the watcher as a different OS user from the server: this user owns the "
                              "audit log, so it could change the evidence.")


def check_state_dir(config, uid=None):
    uid = os.geteuid() if uid is None else uid
    state = Path(config["state_dir"]).expanduser()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.stat(state)
    if info.st_uid != uid or info.st_mode & 0o077:
        raise PermissionError("The watcher's state_dir must belong to the watcher's user and be closed to group "
                              "and others (chmod 700).")


class DayFiles:
    """Lines kept in the state folder, one file for each UTC day they arrived (name-YYYY-MM-DD.jsonl). Each holds up to
    day_megabytes, and only the newest keep_days stay: whoever controls the audit file can't fill the disk."""

    def __init__(self, folder, name, config, clock=_now):
        self.folder, self.name, self.clock = Path(folder), name, clock
        self.limit, self.keep = int(config["day_megabytes"] * 1024 * 1024), config["keep_days"]

    def files(self, since=""):
        """Oldest first, from the day since on."""
        days = "[0-9]" * 4 + "-" + "[0-9]" * 2 + "-" + "[0-9]" * 2
        return [path for path in sorted(self.folder.glob(f"{self.name}-{days}.jsonl")) if path.stem[-10:] >= since]

    def add(self, data):
        """Append complete lines; returns whether all of them fitted."""
        path = self.folder / f"{self.name}-{self.clock():%Y-%m-%d}.jsonl"
        new = not path.exists()
        with open(path, "ab", opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
            room = max(0, self.limit - os.fstat(handle.fileno()).st_size)
            handle.write(data if len(data) <= room else data[:data.rfind(b"\n", 0, room) + 1])
        if new:
            for old in self.files()[:-self.keep]:
                if old != path:
                    old.unlink()
        return len(data) <= room

    def record(self, line):
        return self.add((json.dumps(line, ensure_ascii=True, sort_keys=True) + "\n").encode("ascii"))

    def lines(self, since=""):
        for path in self.files(since):
            with open(path, "rb") as handle:
                for raw in handle:
                    yield raw.rstrip(b"\n")


def _run(runner, command, timeout, payload=None, env=None):
    """(ok, stdout bytes, what to record). The record holds an exit code or error type, never output."""
    try:
        done = runner(command, input=payload, capture_output=True, timeout=timeout, check=False,
                      env={**os.environ, **(env or {})})
    except subprocess.TimeoutExpired:
        return False, b"", {"error": "timeout"}
    except (OSError, ValueError) as exc:
        return False, b"", {"error": type(exc).__name__}
    return done.returncode == 0, done.stdout or b"", {"exit": done.returncode}


class Notifier:
    """Delivers alerts through the operator's command, groups repeats and retries failures.

    The command gets the alert as JSON on stdin, and GIZMO_ALERT_KIND, GIZMO_ALERT_SEVERITY and
    GIZMO_ALERT_TEXT in its environment. The first alert of a kind goes out at once; more of that kind
    within group_minutes are held back and sent as one grouped alert when the window ends. It names up to HELD_DETAILS
    different ones; the alerts files have them all. An alert that fails retry_attempts times joins late, at most one message
    per kind, which is tried every retry_later_minutes and as soon as any other delivery works."""

    def __init__(self, config, folder, clock=_now, runner=subprocess.run):
        self.command = config["alert_command"]
        self.group = timedelta(minutes=config["group_minutes"])
        self.attempts, self.retry = config["retry_attempts"], timedelta(seconds=config["retry_seconds"])
        self.later = timedelta(minutes=config["retry_later_minutes"])
        self.timeout = config["command_timeout_seconds"]
        self.log = DayFiles(folder, "deliveries", config, clock)
        self.clock, self.runner = clock, runner
        self.windows = {}  # kind -> [window start, alerts held back, up to HELD_DETAILS different ones, whether more]
        self.queue = []  # [message, attempts made, next attempt]
        self.late = {}  # kind -> [when first raised, alerts undelivered, up to HELD_DETAILS different ones, whether more]
        self.next_late = clock()

    def dump(self):
        return {"windows": {kind: [start.isoformat(), *held] for kind, (start, *held) in self.windows.items()},
                "queue": [[message, made, due.isoformat()] for message, made, due in self.queue],
                "late": [[kind, *entry] for kind, entry in self.late.items()],  # in order
                "next_late": self.next_late.isoformat()}

    def restore(self, data):
        self.windows = {kind: [_time(start), int(held), list(named), bool(more)]
                        for kind, (start, held, named, more) in data["windows"].items() if _time(start)}
        self.queue = [[message, int(made), _time(due) or self.clock()] for message, made, due in data["queue"]]
        self.late = {kind: [str(first), int(count), list(named), bool(more)]
                     for kind, first, count, named, more in data.get("late", [])}
        self.next_late = _time(data.get("next_late")) or self.clock()

    def send(self, message, group=True):
        now = self.clock()
        kind = message["kind"]
        if group:
            if not self._end_window(kind, now) and kind in self.windows:
                window = self.windows[kind]
                self._hold(window, message)
                return
            self.windows[kind] = [now, 0, [], False]
        self._attempt([message, 0, now])

    @staticmethod
    def _hold(entry, message):
        """Count a message in [when, count, up to HELD_DETAILS different ones, whether more]."""
        entry[1] += message.get("grouped", 1)
        item = {"text": message["text"], "details": message["details"]}
        if item not in entry[2]:
            if len(entry[2]) < HELD_DETAILS:
                entry[2].append(item)
            else:
                entry[3] = True

    @staticmethod
    def _combined(kind, opening, count, named, more, now):
        text = " ".join([opening, *dict.fromkeys(item["text"] for item in named),
                         *(["There are others: see the alerts files."] if more else [])])
        return {"kind": kind, "severity": SEVERITY.get(kind, "warning"), "ts": _stamp(now), "text": text,
                "details": {"alerts": [item["details"] for item in named]}, "grouped": count}

    def _end_window(self, kind, now):
        """Send what was held back for this kind if its window is over; returns whether it was over."""
        start, held, named, more = self.windows.get(kind, (now, 0, [], False))
        over = now - start >= self.group
        if over and held:
            self.windows[kind] = [now, 0, [], False]
            opening = f"{held} more {kind} {'alert' if held == 1 else 'alerts'} since {_stamp(start)}."
            self._attempt([self._combined(kind, opening, held, named, more, now), 0, now])
        elif over:
            del self.windows[kind]
        return over

    def tick(self):
        now = self.clock()
        for kind in list(self.windows):
            self._end_window(kind, now)
        due, self.queue = [item for item in self.queue if item[2] <= now], [item for item in self.queue if item[2] > now]
        for item in due:
            self._attempt(item)
        self._send_late()

    def _send_late(self):
        """Try the undelivered alerts, stopping at the first that fails: a broken command may take its whole timeout."""
        for kind in list(self.late):
            now = self.clock()
            if now < self.next_late:
                return
            first, count, named, more = self.late[kind]
            opening = f"Delayed: {count} {kind} {'alert' if count == 1 else 'alerts'} since {first} could not be delivered before."
            if not self._deliver(self._combined(kind, opening, count, named, more, now), {"late": True}):
                self.late[kind] = self.late.pop(kind)  # the next try starts with another kind
                self.next_late = now + self.later
                return
            del self.late[kind]

    def deliver_once(self, message):
        """One attempt, recorded and never retried: for the test alert."""
        return self._deliver(message, {"attempt": 1})

    def _attempt(self, item):
        message, made = item[0], item[1] + 1
        ok = self._deliver(message, {"attempt": made})
        now = self.clock()
        if ok:
            self.next_late = now  # delivery works, so what is late need not wait
        elif made < self.attempts:
            self.queue.append([message, made, now + self.retry])
        else:
            if not self.late:
                self.next_late = now + self.later
            self._hold(self.late.setdefault(message["kind"], [message["ts"], 0, [], False]), message)

    def _deliver(self, message, record):
        """Run the operator's command once and record it; returns whether it worked."""
        ok, _, result = _run(self.runner, self.command, self.timeout, json.dumps(message).encode(),
                             {"GIZMO_ALERT_KIND": message["kind"], "GIZMO_ALERT_SEVERITY": message["severity"],
                              "GIZMO_ALERT_TEXT": message["text"]})
        self.log.record({"ts": _stamp(self.clock()), "kind": message["kind"], "delivered": ok, **record, **result})
        return ok


class Watcher:
    """Reads new audit lines into its own copy and turns them into alerts and daily summaries."""

    def __init__(self, config, clock=_now, runner=subprocess.run, awake=None):
        self.config, self.clock, self.runner = config, clock, runner
        # Seconds this computer has been awake. Silence is measured with it, because the server writes no
        # heartbeat while the computer sleeps. time.monotonic stops during sleep and is shared by processes.
        self.awake = awake or (time.monotonic if clock is _now else lambda: clock().timestamp())
        self.audit = Path(config["audit_log"]).expanduser()
        self.folder = Path(config["state_dir"]).expanduser()
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.copy, self.alerts, self.closes = (DayFiles(self.folder, name, config, clock)
                                               for name in ("audit-copy", "alerts", "closes"))
        self.state_path = self.folder / "state.json"
        self.notifier = Notifier(config, self.folder, clock, runner)
        self.state = self._load()
        self.windows = {name: deque() for name in ("reads", "withdrawals", "rejections")}  # [time, amount]
        self.running = self.state.get("running") is True
        self.stopped = self.state.get("stopped") is True  # the last live line was a stop
        self.silent = self.state.get("silent") is True
        self.unreadable = self.state.get("unreadable") is True
        self.last_line = self.state.get("last_line")  # [clock time, awake seconds]
        if not (isinstance(self.last_line, list) and len(self.last_line) == 2 and _time(self.last_line[0])
                and isinstance(self.last_line[1], (int, float))):
            self._heard()
        self.next_tunnel = _time(self.state.get("next_tunnel")) or clock()
        self.closed_at = _time(self.state.get("closed_at"))
        due = self.state.get("close_due")  # a serious alert that came after this pass's close had failed
        self.close_due = due if isinstance(due, str) and due in SEVERITY else None
        self.close_tried = False  # in this pass
        self.hasher = None  # SHA-256 of everything read so far; rebuilt from the file after a restart
        self.next_verify = clock()
        self.behind = False  # whether the last pass left lines unread
        try:
            for name, entries in self.state.get("bursts", {}).items():
                self.windows[name].extend([_time(at), int(amount)] for at, amount in entries if _time(at))
            if "notifier" in self.state:
                self.notifier.restore(self.state["notifier"])
        except (AttributeError, KeyError, TypeError, ValueError):
            sys.stderr.write("gizmo-core-watch: part of the saved state was unusable and was dropped\n")

    # State --------------------------------------------------------------------------------------

    def _load(self):
        try:
            data = json.loads(self.state_path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self):
        self.state.update(running=self.running, stopped=self.stopped, silent=self.silent, unreadable=self.unreadable,
                          last_line=self.last_line, next_tunnel=self.next_tunnel.isoformat(),
                          closed_at=self.closed_at.isoformat() if self.closed_at else None, close_due=self.close_due,
                          bursts={name: [[at.isoformat(), amount] for at, amount in window]
                                  for name, window in self.windows.items()},
                          notifier=self.notifier.dump())
        temp = self.state_path.with_name("state.json.tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(self.state, handle, sort_keys=True)
        os.replace(temp, self.state_path)

    def _heard(self):
        self.last_line, self.silent = [self.clock().isoformat(), self.awake()], False

    # Alerts -------------------------------------------------------------------------------------

    def alert(self, kind, text=None, **details):
        now = self.clock()
        message = {"kind": kind, "severity": SEVERITY[kind], "ts": _stamp(now),
                   "text": text or TEXT[kind].format(**details), "details": details}
        self.alerts.record(message)
        self.notifier.send(message, group=kind not in ("daily_summary", "test"))
        if kind in self.config["close_on"]:
            self._close(kind)
        return message

    def _close(self, kind):
        """Run the close command, once per close_again_minutes: the operator reopens the endpoint. One that failed is
        tried again for the next serious alert, but at most once a pass, since a hung one takes its whole timeout."""
        now = self.clock()
        close = self.config.get("close_command")
        if not close or (self.closed_at and now - self.closed_at < timedelta(minutes=self.config["close_again_minutes"])):
            self.close_due = None
            return
        if self.close_tried:
            self.close_due = kind
            return
        self.close_tried, self.close_due = True, None
        ok, _, result = _run(self.runner, close, self.config["command_timeout_seconds"])
        if ok:
            self.closed_at = now
        self.closes.record({"ts": _stamp(now), "trigger": kind, **result})
        self.alert("endpoint_closed" if ok else "endpoint_close_failed", trigger=kind)

    def _burst(self, name, kind, now, amount=1):
        limit = self.config[name]
        window = self.windows[name]
        window.append([now, amount])
        while window and window[0][0] <= now - timedelta(minutes=limit["minutes"]):
            window.popleft()
        count = sum(entry[1] for entry in window)
        if count > limit["count"]:
            self.alert(kind, count=count, minutes=limit["minutes"])
            window.clear()  # a new alert needs a new burst; repeats are grouped anyway

    def observe(self, line, since=None):
        """Check one line from _checked. It counts at the time it was written, so lines read after a pause don't look
        like a burst. since is the previous pass: a new line can't be older, whatever its time claims."""
        now = self.clock()
        written = _time(line.get("ts")) or now
        written = max(written, since - CLOCK_SLACK if since is not None else now - timedelta(days=1))
        now = min(written, now)
        event = line.get("event")
        if event == "stop":
            self.running, self.stopped = False, True
        elif event in LIVE_EVENTS:
            self.running, self.stopped = True, False
        left_out = line.get("unverified_left_out")
        if left_out:
            self._burst("rejections", "rejection_flood", now, left_out)
        if event != "remote_request":
            return
        accepted = line.get("client_id") is not None
        outcome, reason = line.get("outcome"), line.get("reason")
        if outcome in ("unauthorized", "forbidden") and reason in IDENTITY_REASONS:
            self.alert("token_wrong_identity", reason="subject" if reason == "wrong_subject" else "client",
                       **({"remote_addr": line["remote_addr"]} if "remote_addr" in line else {}))
        if (outcome in ("unauthorized", "forbidden") and reason != "expired") or (
                outcome == "rate_limited" and not accepted):
            self._burst("rejections", "rejection_flood", now)
        if accepted and self.config["networks"]:
            address = line.get("remote_addr")
            if address is None:
                self.alert("caller_unknown", client_id=line["client_id"])
            elif not any(ipaddress.ip_address(address) in network for network in self.config["networks"]):
                self.alert("unexpected_network", remote_addr=address, client_id=line["client_id"])
        if accepted and line.get("method") == "tools/call" and outcome in ("ok", "tool_error"):
            tool = line.get("tool")
            if tool in WITHDRAW_TOOLS:
                self._burst("withdrawals", "withdrawal_burst", now)
            elif tool not in WRITE_TOOLS and tool != "unknown":
                self._burst("reads", "read_burst", now)

    # The audit file -----------------------------------------------------------------------------

    def _read_range(self, handle, start, length):
        handle.seek(start)
        return handle.read(length)

    def _rebaseline(self, size, handle):
        self.state.update(offset=size, head=hashlib.sha256(self._read_range(handle, 0, min(size, HEAD_BYTES))).hexdigest(),
                          tail=hashlib.sha256(self._read_range(handle, max(0, size - HEAD_BYTES),
                                                               min(size, HEAD_BYTES))).hexdigest())

    def _hash_prefix(self, handle, size):
        digest = hashlib.sha256()
        handle.seek(0)
        while size > 0 and (block := handle.read(min(size, 1024 * 1024))):
            digest.update(block)
            size -= len(block)
        return digest

    def _altered(self, handle, offset):
        """Whether any byte already read has changed. The start and end are compared at every pass; the whole
        of a file up to FULL_CHECK_BYTES too, and of a larger one every verify_minutes and after a restart."""
        if not offset:
            self.hasher = hashlib.sha256()
            return False
        head = hashlib.sha256(self._read_range(handle, 0, min(offset, HEAD_BYTES))).hexdigest()
        tail = hashlib.sha256(self._read_range(handle, max(0, offset - HEAD_BYTES), min(offset, HEAD_BYTES))).hexdigest()
        changed = head != self.state.get("head") or tail != self.state.get("tail")
        if changed or self.hasher is None or offset <= FULL_CHECK_BYTES or self.clock() >= self.next_verify:
            self.next_verify = self.clock() + timedelta(minutes=self.config["verify_minutes"])
            current = self._hash_prefix(handle, offset)
            changed = changed or current.hexdigest() != self.state.get("digest")
            self.hasher = current
        return changed

    def knows_log(self):
        return "offset" in self.state

    def refused(self):
        """The log it knew now belongs to the watcher's own user, so this run ends here; say so first."""
        if not self.unreadable:
            self.unreadable = True
            self.alert("audit_log_unreadable")
        self.notifier.tick()
        self._save()

    def _own(self, info):
        """Whether the opened file is one of the watcher's own, which it would keep feeding."""
        return any(os.path.samestat(info, path.stat()) for path in self.folder.iterdir())

    def _tampered(self, kind):
        # Whether or not the server runs: whoever can change the file can also write a stop line first.
        self.alert(kind)
        self.copy.record({"watcher": kind, "ts": _stamp(self.clock())})

    def poll(self):
        """Copy and check whatever the audit file gained since the last poll."""
        try:
            # Not blocking, and only a regular file: the server's user could leave a pipe here that never answers,
            # or a link to a file of the watcher's own.
            fd = os.open(self.audit, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or (info.st_ino != self.state.get("inode") and self._own(info)):
                os.close(fd)
                raise OSError("not a regular file of the server's")
            handle = os.fdopen(fd, "rb")
        except FileNotFoundError:
            if self.state.get("inode") is not None:
                self._tampered("audit_log_rewritten")
                self.state.update(inode=None, offset=0, head=None, tail=None, digest=None,
                                  history="all" if self.state.get("history") == "all" else "old")
                self.hasher = None
            elif not self.unreadable:
                self.unreadable = True
                self.alert("audit_log_unreadable")
            self._save()
            return
        except OSError:
            # Not evidence that it changed, but nothing can be seen until it is readable again.
            if not self.unreadable:
                self.unreadable = True
                self.alert("audit_log_unreadable")
            self._save()
            return
        self.unreadable = False
        with handle:
            info = os.fstat(handle.fileno())
            offset = self.state.get("offset", 0)
            # Lines already there when the watcher first sees a file are history: copied and used for
            # whether the server runs, but not checked. A file that was replaced, cut short or changed is read
            # again from its start, skipping lines the copy already has; any other counts as new, whatever its time.
            # history is "all" or "old" until the file is read to its end.
            since = _time(self.state.get("polled_at"))
            history = self.state.get("history") or ("all" if self.state.get("inode") is None else None)
            changed = None
            if self.state.get("inode") not in (None, info.st_ino):
                changed = "audit_log_rewritten"
            elif info.st_size < offset:
                changed = "audit_log_shrank"
            elif self._altered(handle, offset):
                changed = "audit_log_rewritten"
            if changed:
                self._tampered(changed)
                offset, history = 0, history or "old"
                self.state.update(offset=0, head=None, tail=None, digest=None)
                self.hasher = hashlib.sha256()
            self.state["inode"] = info.st_ino
            data = self._read_range(handle, offset, min(info.st_size - offset, MAX_PASS_BYTES))
            caught_up = offset + len(data) >= info.st_size
            self.behind = not caught_up
            complete = data[:data.rfind(b"\n") + 1]
            if not complete and len(data) == MAX_PASS_BYTES:
                complete = data  # no server line is this long: take it as a malformed one and move on
            if complete:
                malformed, kept, fresh = 0, [], []
                lines = complete.rstrip(b"\n").split(b"\n")
                known = set(lines).intersection(self.copy.lines()) if history == "old" else ()
                for raw in lines:
                    if raw in known:
                        continue
                    line, sound = _checked(raw)
                    malformed += not sound
                    kept.append(raw + b"\n")
                    if line is not None:
                        fresh.append(line)
                if kept:
                    self._heard()
                    if not self.copy.add(b"".join(kept)):
                        self._copy_full()
                for line in fresh:
                    if history != "all":
                        self.observe(line, since)
                    elif line.get("event") in LIVE_EVENTS | {"stop"}:
                        self.running = line["event"] != "stop"
                if malformed and history != "all":
                    self.alert("audit_log_malformed", count=malformed)
            self.hasher.update(complete)
            self._rebaseline(offset + len(complete), handle)
            self.state.update(digest=self.hasher.hexdigest(), history=None if caught_up else history)
            if caught_up:  # until then, unread lines may be older than this pass
                self.state["polled_at"] = self.clock().isoformat()
        self._save()

    def _copy_full(self):
        today, full = self.clock().strftime("%Y-%m-%d"), self.state.get("copy_full", [])
        if today not in full:
            self.state["copy_full"] = [*full, today][-self.config["keep_days"]:]
            self.alert("audit_copy_full", megabytes=self.config["day_megabytes"])

    def _silence(self):
        minutes = self.config["silence_minutes"]
        if not (self.running or self.stopped) or self.silent or self.unreadable:
            return
        awake = self.awake()
        if awake < self.last_line[1]:  # the computer restarted, and that clock with it: start counting again
            self._heard()
            return
        quiet = min((self.clock() - _time(self.last_line[0])).total_seconds(), awake - self.last_line[1])
        if quiet >= minutes * 60:
            self.silent = True
            self.alert("audit_log_stopped" if self.running else "server_stopped", minutes=minutes)

    # The tunnel ---------------------------------------------------------------------------------

    def check_tunnel(self):
        command = self.config.get("tunnel_command")
        if not command or self.clock() < self.next_tunnel:
            return
        self.next_tunnel = self.clock() + timedelta(minutes=self.config["tunnel_minutes"])
        ok, output, result = _run(self.runner, command, self.config["command_timeout_seconds"])
        if not ok:
            self.alert("tunnel_check_failed", **result)
            return
        digest = hashlib.sha256(output).hexdigest()
        if self.state.get("tunnel") not in (None, digest):
            self.alert("tunnel_changed")
        self.state["tunnel"] = digest
        self._save()

    # The daily summary --------------------------------------------------------------------------

    def summaries(self, days):
        """Counts for each of these UTC days from the watcher's own copy, and how many lines each had."""
        found = {day: [defaultdict(Counter), Counter(), 0, 0] for day in days}
        for raw in self.copy.lines(min(days)):  # a day's lines can arrive later than that day
            line, _ = _checked(raw)
            entry = found.get(line.get("ts", "")[:10]) if line else None
            if entry is None:
                continue
            calls, rejections = entry[:2]
            entry[3] += 1
            if line.get("unverified_left_out"):
                rejections["not_logged"] += line["unverified_left_out"]
            if line.get("event") == "remote_other_path":
                entry[2] += 1 + line.get("other_left_out", 0)
            if line.get("event") != "remote_request":
                continue
            if line.get("outcome") in ("unauthorized", "forbidden"):
                rejections[_name(rejections, line.get("reason"))] += 1
            elif line.get("client_id") is not None and line.get("method") == "tools/call":
                tools = calls[_name(calls, line["client_id"])]
                tools[_name(tools, line.get("tool"))] += 1
        full = set(self.state.get("copy_full", []))
        return [({"day": day, "accepted": sum(sum(t.values()) for t in calls.values()),
                  "accepted_by_client_and_tool": {client: dict(sorted(t.items())) for client, t in sorted(calls.items())},
                  "rejected": sum(rejections.values()), "rejected_by_reason": dict(sorted(rejections.items())),
                  "other_paths": other, **({"incomplete": True} if day in full else {})}, lines)
                for day, (calls, rejections, other, lines) in found.items()]

    def summary(self, day):
        return self.summaries([day])[0][0]

    def _daily(self):
        """One message after each UTC day. After days off it covers every day missed that had lines, and yesterday."""
        today = self.clock().date()
        try:
            last = date.fromisoformat(self.state.get("summarized_through"))
        except (TypeError, ValueError):
            last = None
        if last is None or last > today:
            self.state["summarized_through"] = today.isoformat()
            self._save()
            return
        if today == last or self.behind:  # a backlog may still hold lines of those days
            return
        last = max(last, today - timedelta(days=self.config["keep_days"]))
        days = [(last + timedelta(days=n)).isoformat() for n in range((today - last).days)]
        results = self.summaries(days)
        results = [result for result, lines in results[:-1] if lines] + [results[-1][0]]
        text = " ".join(TEXT["daily_summary"].format(**result)
                        + (" The copy filled up that day, so there were more." if "incomplete" in result else "")
                        for result in results)
        self.alert("daily_summary", text=text, **(results[0] if len(results) == 1 else {"days": results}))
        self.state["summarized_through"] = today.isoformat()
        self._save()

    def step(self):
        """One pass: the file, the silence check, the tunnel, the summary and pending deliveries."""
        self.close_tried = False
        self.poll()
        self._silence()
        self.check_tunnel()
        if self.close_due and not self.close_tried:
            self._close(self.close_due)
        self._daily()
        self.notifier.tick()
        self._save()

    def test_alert(self):
        message = {"kind": "test", "severity": "info", "ts": _stamp(self.clock()), "text": TEXT["test"], "details": {}}
        return self.notifier.deliver_once(message)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", type=Path, required=True, help="The watcher's JSON configuration.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Watch the audit log until stopped.")
    run.add_argument("--once", action="store_true", help="One pass, then exit (for a scheduler).")
    commands.add_parser("test-alert", help="Send a sample alert through alert_command.")
    report = commands.add_parser("summary", help="Print a day's summary from the watcher's copy.")
    report.add_argument("--day", help="UTC day, YYYY-MM-DD (default today).")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.command != "run":
            check_state_dir(config)
        if args.command == "test-alert":
            delivered = Watcher(config).test_alert()
            print(json.dumps({"delivered": delivered}))
            raise SystemExit(0 if delivered else 1)
        if args.command == "summary":
            print(json.dumps(Watcher(config).summary(args.day or _now().strftime("%Y-%m-%d"))))
            return
        check_state_dir(config)
        watcher = Watcher(config)
        try:
            check_separation(config, known=watcher.knows_log())
        except PermissionError:
            if watcher.knows_log():
                watcher.refused()
            raise
        while True:
            watcher.step()
            if args.once:
                return
            time.sleep(config["poll_seconds"])
    except (ValueError, PermissionError) as exc:
        sys.stderr.write(f"gizmo-core-watch: {exc}\n")
        raise SystemExit(1)
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
