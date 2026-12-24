#!/usr/bin/env python3
"""Failed Gizmo calls, grouped into problems an agent or person can pick up and fix.

  gizmo_problems.py list [--days 14] [--all] [--json]   open problems, most frequent first
  gizmo_problems.py brief SIGNATURE                     a self-contained fix brief for one problem
  gizmo_problems.py mark SIGNATURE STATUS [--note ...]  fixed | wontfix | expected | open
  gizmo_problems.py collect                             gather failures from the operational logs now

Core writes one row per failed tool call to each profile's telemetry/problems-YYYY-MM.jsonl: the
scrubbed error message and the Core frames where it failed, never the call's arguments. Those rows have
source "call". collect() adds failures that never pass through a tool call, from files it only reads:
server tracebacks and failed starts in runtime/mcp.log, failed or rolled-back deploys, failed reviews and
refused merges, failed backups, failed coordinator runs and worker dispatches, and slow-call regressions
in metrics-daily.jsonl (see SLOW). It writes them to problems/collected-YYYY-MM.jsonl, never into Core's
telemetry, so the deploy's rollback watch still sees only failed calls. Each event is collected once:
cursors and seen IDs live in problems/sources.json. Collected rows carry a normalized message and no
arguments, record content or log detail. Listing problems collects first.

Problems with the same tool, error type and message (IDs and numbers removed) share a signature. Triage
decisions live in problems/state.json under the local root. A problem marked fixed that happens again
after the mark is shown as regressed. Nothing here runs inside a Gizmo call.

Not covered: calls that succeed but return a wrong or empty answer, and conversations where an agent
should have saved something but never called Gizmo. Neither leaves a failure to collect.
"""
import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(os.environ.get("GIZMO_LOCAL_ROOT", "~/.gizmo/local-postgres")).expanduser()
STATUSES = ("open", "fixed", "wontfix", "expected")
SAMPLES = 3
KEEP_MONTHS = 3
# A slow-call regression: one day's p95 for a tool is more than SLOW["factor"] times the median of that tool's
# daily p95 over the previous SLOW["baseline_days"] days, and at least SLOW["min_extra_ms"] slower, on a day
# with at least SLOW["min_calls"] calls, with at least SLOW["min_baseline_days"] earlier days to compare.
# Doubling filters the day-to-day noise of small samples; the floor keeps fast tools from flagging on a few ms.
SLOW = {"factor": 2.0, "min_extra_ms": 500, "min_calls": 5, "baseline_days": 14, "min_baseline_days": 5}
DEPLOY_FAILURES = {"build_failed", "smoke_failed", "rolled_back"}
REVIEW_FAILURES = {"review_failed", "merge_refused", "state_damaged"}

_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_IDENTIFIER = re.compile(r"\b[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*[-_][0-9a-f]{6,}\b", re.I)
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.I)
_NUMBER = re.compile(r"\d+")
_TOOL_PREFIX = re.compile(r"^Error executing tool \S+: ")


def _lines(path):
    try:
        with open(path) as handle:
            for line in handle:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


def normalize(message):
    text = _TOOL_PREFIX.sub("", str(message or ""))
    for pattern, token in ((_QUOTED, "'…'"), (_IDENTIFIER, "<id>"), (_HEX, "<id>"), (_NUMBER, "<n>")):
        text = pattern.sub(token, text)
    return " ".join(text.split())[:300]


def signature(row):
    key = "|".join((str(row.get("tool")), str(row.get("error_category")), normalize(row.get("message"))))
    return hashlib.sha256(key.encode()).hexdigest()[:10]


def rows(root=ROOT):
    for path in sorted((root / "runtime" / "profiles").glob("*/telemetry/problems-*.jsonl")):
        for row in _lines(path):
            if row.get("ts") and row.get("tool"):
                yield {"source": "call", **row}
    for path in sorted((root / "problems").glob("collected-*.jsonl")):
        for row in _lines(path):
            if row.get("ts") and row.get("tool"):
                yield row


# ---- collecting failures that never pass through a tool call -------------------------------------------------
def _stamp(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()


def _event(source, tool, category, message, ts, **extra):
    """A collected row: only the normalized message, so log detail and record content never get copied."""
    return {"problem_schema": 1, "source": source, "ts": ts, "tool": tool, "outcome": "error",
            "error_category": category, "message": normalize(message)[:200], **extra}


def _tail(path, cursor):
    """Lines appended since the cursor, and the new cursor; a replaced or truncated file starts over."""
    try:
        info = path.stat()
    except OSError:
        return [], cursor
    offset = cursor.get("offset", 0) if cursor.get("inode") == info.st_ino and cursor.get("offset", 0) <= info.st_size else 0
    with open(path, "rb") as handle:
        handle.seek(offset)
        data = handle.read()
    complete = data[:data.rfind(b"\n") + 1]  # leave a partly written last line for next time
    return complete.decode("utf-8", "replace").splitlines(), {"inode": info.st_ino, "offset": offset + len(complete)}


def _json_rows(lines):
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield row


_FRAME = re.compile(r'File "[^"]*?(gizmo_core/[^"]+)", line (\d+), in (\S+)')
_EXCEPTION = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Warning)?): ?(.*)$")


def from_server_log(lines, ts, pending_start=False):
    """Tracebacks, and shared-server starts that never reached listening, in runtime/mcp.log (no timestamps).
    Returns the rows and whether the last shared-server start is still waiting for its listening line."""
    out, frames, in_trace = [], [], False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("Traceback (most recent call last)"):
            in_trace, frames = True, []
            continue
        if in_trace:
            frame = _FRAME.search(line)
            if frame:
                frames.append(f"{frame.group(1).rsplit('/', 1)[-1]}:{frame.group(2)} {frame.group(3)}")
                continue
            if line.startswith((" ", "\t")) or not stripped:
                continue
            match = _EXCEPTION.match(stripped)
            name, message = (match.group(1).rsplit(".", 1)[-1], match.group(2)) if match else ("Traceback", stripped)
            out.append(_event("server", "server", name, message or name, ts, frames=frames[-4:]))
            in_trace = False
            continue
        if stripped.startswith("{"):
            try:
                row = json.loads(stripped)
            except ValueError:
                continue
            if row.get("event") == "start" and row.get("mode") == "serve-socket-parent":
                if pending_start:
                    out.append(_event("server", "server", "start_failed", "shared server started but never listened", ts))
                pending_start = True
            elif row.get("event") == "listening":
                pending_start = False
    return out, pending_start


def from_deploy_log(lines):
    out = []
    for row in _json_rows(lines):
        event, ts = row.get("event"), _stamp(row.get("time"))
        if not ts:
            continue
        if event in DEPLOY_FAILURES:
            out.append(_event("deploy", "deploy", event, row.get("reason") or event, ts,
                              ref=row.get("release") or row.get("commit")))
        elif event == "held" and row.get("reason") != "schema change":  # a schema change waits by design
            out.append(_event("deploy", "deploy", "held", row.get("reason") or "held", ts))
    return out


def from_review_log(lines):
    return [_event("review", "review", row["event"], row["event"].replace("_", " "), _stamp(row.get("time")),
                   ref=f"PR #{row['pr']}" if row.get("pr") is not None else None)
            for row in _json_rows(lines) if row.get("event") in REVIEW_FAILURES and _stamp(row.get("time"))
            # damaged state is logged every pass it refuses; only the pass that first saw it counts
            and (row["event"] != "state_damaged" or row.get("new") is True)]


def from_backup_log(lines):
    return [_event("backup", "backup", "backup_failed", f"nightly backup {row.get('status') or 'failed'}",
                   _stamp(row.get("time")), ref=row.get("backup"))
            for row in _json_rows(lines) if row.get("status") != "ok" and _stamp(row.get("time"))]


def how_it_failed(row):
    """A plain category for a failed model run, from fields the run records; never its note or output."""
    code = row.get("exit_code")
    if row.get("model_pin_honoured") is False:
        return "ran on a model other than its pin"
    if code == "timeout":
        return "hit its time limit"
    if isinstance(code, str) and code.startswith("prepare_failed"):
        return "failed while preparing, before the session started"
    if isinstance(code, int) and code != 0:
        return "session exited with an error"
    if code is None and not row.get("num_turns"):
        return "failed before a session ran"
    return "failed after the session finished"


def from_coordinator_log(lines):
    return [_event("coordinator", "coordinator", "run_failed", f"coordinator run {how_it_failed(row)}",
                   _stamp(row.get("started_at") or row.get("time")), ref=row.get("run_id"))
            for row in _json_rows(lines)
            if row.get("status") in {"failed", "error"} and _stamp(row.get("started_at") or row.get("time"))]


def from_dispatch(record):
    """A failed worker dispatch or one that ran on another model; refusals by cap are by design."""
    ts = _stamp(record.get("started_at"))
    if not ts:
        return None
    role = str(record.get("role") or "worker")
    if record.get("model_pin_honoured") is False:
        return _event("dispatch", f"worker:{role}", "model_pin_violation", "worker ran on a model other than its pin", ts,
                      ref=record.get("dispatch_id"))
    if record.get("status") == "failed":
        return _event("dispatch", f"worker:{role}", "dispatch_failed", f"worker dispatch {how_it_failed(record)}", ts,
                      ref=record.get("dispatch_id"))
    return None


def slow_calls(daily, seen):
    """Days whose p95 regressed well above the tool's own baseline (see SLOW). Returns (rows, keys)."""
    history = {}
    for row in daily:
        if row.get("day") and row.get("tool") and isinstance(row.get("p95_ms"), (int, float)):
            history.setdefault((row.get("profile"), row["tool"]), []).append(row)
    out, keys = [], []
    for (profile, tool), days in history.items():
        days.sort(key=lambda r: r["day"])
        for index, row in enumerate(days):
            key = f"{profile}|{tool}|{row['day']}"
            if key in seen or (row.get("calls") or 0) < SLOW["min_calls"]:
                continue
            start = (date.fromisoformat(row["day"]) - timedelta(days=SLOW["baseline_days"])).isoformat()
            earlier = sorted(r["p95_ms"] for r in days[:index] if r["day"] >= start)
            if len(earlier) < SLOW["min_baseline_days"]:
                continue
            baseline = earlier[len(earlier) // 2]
            if row["p95_ms"] > baseline * SLOW["factor"] and row["p95_ms"] - baseline >= SLOW["min_extra_ms"]:
                ts = datetime.combine(date.fromisoformat(row["day"]), datetime.max.time()).astimezone(timezone.utc)
                out.append(_event("latency", tool, "slow_call", "p95 regressed above its baseline", ts.isoformat(),
                                  profile=profile, p95_ms=row["p95_ms"], baseline_p95_ms=baseline))
                keys.append(key)
    return out, keys


@contextmanager
def _collect_lock(folder):
    fd = os.open(folder / "collect.lock", os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def collect(root=ROOT, now=None):
    """Read the operational logs once each and append new failures to problems/collected-YYYY-MM.jsonl."""
    now = now or datetime.now(timezone.utc)
    folder = root / "problems"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _collect_lock(folder):
        try:
            state = json.loads((folder / "sources.json").read_text())
        except (OSError, ValueError):
            state = {}
        cursors, seen = state.setdefault("cursors", {}), state.setdefault("seen", {})
        found = []
        def server(lines):
            rows_found, cursors["server_pending_start"] = from_server_log(lines, now.isoformat(),
                                                                          cursors.get("server_pending_start", False))
            return rows_found
        logs = (("runtime/mcp.log", server), ("deploy/deploy-log.jsonl", from_deploy_log), ("review/review-log.jsonl", from_review_log),
                ("backups/backup-log.jsonl", from_backup_log),
                ("workers/runs/coordinator-log.jsonl", from_coordinator_log))
        for name, parse in logs:
            lines, cursors[name] = _tail(root / name, cursors.get(name, {}))
            found += parse(lines)
        dispatched = set(seen.get("dispatch", []))
        for record in sorted((root / "workers" / "ledger").glob("*/dispatch.json")):
            if record.parent.name in dispatched:
                continue
            try:
                data = json.loads(record.read_text())
            except (OSError, ValueError):
                continue
            if data.get("status") == "running":
                continue  # decided once it finishes
            dispatched.add(record.parent.name)
            row = from_dispatch(data)
            if row:
                found.append(row)
        seen["dispatch"] = sorted(dispatched)
        daily = [r for path in sorted((root / "runtime" / "profiles").glob("*/telemetry/metrics-daily.jsonl"))
                 for r in _lines(path)]
        oldest = (now.date() - timedelta(days=90)).isoformat()
        slow_seen = {k for k in seen.get("slow", []) if k.rsplit("|", 1)[-1] >= oldest}
        rows_found, keys = slow_calls(daily, slow_seen)
        found += rows_found
        seen["slow"] = sorted(slow_seen | set(keys))
        if found:
            month = now.strftime("%Y-%m")
            with open(folder / f"collected-{month}.jsonl", "a") as handle:
                handle.writelines(json.dumps(r, sort_keys=True) + "\n" for r in found)
            os.chmod(folder / f"collected-{month}.jsonl", 0o600)
        cutoff = (now.replace(day=1) - timedelta(days=31 * (KEEP_MONTHS - 1))).strftime("%Y-%m")
        for old in folder.glob("collected-*.jsonl"):
            if old.stem.split("-", 1)[1] < cutoff:
                old.unlink()
        temporary = folder / "sources.json.tmp"
        temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
        os.chmod(temporary, 0o600)
        os.replace(temporary, folder / "sources.json")
    return found


def load_state(root=ROOT):
    try:
        return json.loads((root / "problems" / "state.json").read_text())
    except (OSError, ValueError):
        return {"schema": 1, "problems": {}}


def save_state(state, root=ROOT):
    folder = root / "problems"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = folder / "state.json.tmp"
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, folder / "state.json")


def group(all_rows, state, since=None):
    """Problems by signature, with counts in the window and their triage status."""
    found = {}
    for row in all_rows:
        if since and row["ts"] < since:
            continue
        sig = signature(row)
        entry = found.setdefault(sig, {
            "signature": sig, "source": row.get("source", "call"), "tool": row.get("tool"), "error_category": row.get("error_category"),
            "pattern": normalize(row.get("message")), "count": 0, "first_seen": row["ts"], "last_seen": row["ts"],
            "builds": Counter(), "apps": Counter(), "profiles": Counter(), "frames": Counter(), "samples": []})
        entry["count"] += 1
        entry["first_seen"] = min(entry["first_seen"], row["ts"])
        entry["last_seen"] = max(entry["last_seen"], row["ts"])
        entry["builds"][row.get("core_build") or row.get("version") or "unknown"] += 1
        entry["apps"][row.get("app") or row.get("saved_by") or "unknown"] += 1
        entry["profiles"][row.get("profile") or "unknown"] += 1
        if row.get("frames"):
            entry["frames"][" > ".join(row["frames"])] += 1
        if len(entry["samples"]) < SAMPLES and row.get("message") not in [s["message"] for s in entry["samples"]]:
            entry["samples"].append({"ts": row["ts"], "message": row.get("message"), "request_id": row.get("request_id"),
                                     "ref": row.get("ref")})
    out = []
    for sig, entry in found.items():
        triage = state.get("problems", {}).get(sig, {})
        status = triage.get("status", "open")
        if status == "fixed" and triage.get("marked_at") and entry["last_seen"] > triage["marked_at"]:
            status = "regressed"
        entry.update(status=status, note=triage.get("note"), marked_at=triage.get("marked_at"),
                     builds=dict(entry["builds"]), apps=dict(entry["apps"]), profiles=dict(entry["profiles"]),
                     frames=[f for f, _ in entry["frames"].most_common(3)])
        out.append(entry)
    return sorted(out, key=lambda e: (e["status"] not in {"open", "regressed"}, -e["count"], e["last_seen"]))


def problems(root=ROOT, days=14, include_closed=False, today=None, gather=True):
    today = today or date.today()
    if gather:
        collect(root)
    since = (datetime.combine(today - timedelta(days=days - 1), datetime.min.time()).astimezone(timezone.utc).isoformat()
             if days else None)
    found = group(rows(root), load_state(root), since)
    return [p for p in found if include_closed or p["status"] in {"open", "regressed"}]


def summary(root=ROOT, days=7, today=None):
    found = problems(root, days, include_closed=True, today=today)
    statuses = Counter(p["status"] for p in found)
    sources = Counter(p.get("source", "call") for p in found if p["status"] in {"open", "regressed"})
    return {"by_source": dict(sources), "open": statuses["open"], "regressed": statuses["regressed"], "closed": sum(
        statuses[s] for s in ("fixed", "wontfix", "expected")), "failed_calls": sum(
        p["count"] for p in found if p["status"] in {"open", "regressed"}),
        "top": [{k: p[k] for k in ("signature", "source", "tool", "error_category", "count", "pattern")}
                for p in found if p["status"] in {"open", "regressed"}][:5]}


def as_table(found):
    if not found:
        return "No open problems.\n"
    lines = ["| Signature | Status | Count | Source | Tool | Error | Last seen | Pattern |",
             "|---|---|---:|---|---|---|---|---|"]
    for p in found:
        pattern = p["pattern"].replace("|", "\\|")
        lines.append(f"| {p['signature']} | {p['status']} | {p['count']} | {p.get('source', 'call')} | {p['tool']} "
                     f"| {p['error_category']} "
                     f"| {p['last_seen'][:16]} | {pattern[:120]} |")
    return "\n".join(lines) + "\n"


KINDS = {
    "server": "The shared server raised this outside any tool call, or started without ever listening. Find the "
              "Core code in the frames and fix the cause; the message is normalized and the traceback detail is in "
              "the server log on the owner's machine, not here.",
    "deploy": "A deploy failed or rolled back (tools/gizmo_deploy.py). Find why from the event and fix the code or "
              "the check. The deployer is a held path, so a fix waits for the owner.",
    "review": "The review gate (tools/gizmo_review.py) produced no verdict, GitHub refused its merge, or its "
              "state file was damaged. Find the cause; the gate is a held path, so a fix waits for the owner. A "
              "damaged state file is repaired by the owner, not by a code change, so the fixer does not take it.",
    "backup": "A nightly backup failed (ops/nightly-backup.sh). Find the cause; ops/ is a held path.",
    "coordinator": "A coordinator run failed (tools/claude_coordinator.py). Find the cause in the tool and fix it.",
    "dispatch": "A worker dispatch failed or ran on a model other than its pin (tools/claude_dispatch.py). Find the "
                "cause; a pin violation must never pass silently.",
    "latency": "This tool's slowest calls (p95) became much slower than its own two-week baseline. Find the change "
               "that made it slow, and add a test that bounds the work it does (queries, rows read, payload size).",
}


def brief(problem):
    """Instructions for a coding session that fixes one problem; it carries no workspace content."""
    category, source = problem["error_category"], problem.get("source", "call")
    kind = KINDS.get(source) or ("The server rejected the call's arguments before any Core code ran. Decide whether the tool's "
            "description, parameter names or guidance led the app to call it wrongly, and fix that." if category == "invalid_request"
            else "A Core handler raised this error. Decide whether it is a defect, an unclear message that led the "
            "app astray, or a correct refusal the app should have avoided, and fix the cause.")
    lines = [f"# Gizmo problem {problem['signature']}: {problem['tool']} ({category}, from {source})", "",
             f"Status: {problem['status']}. {problem['count']} {'failed calls' if source == 'call' else 'occurrences'} from {problem['first_seen'][:16]} "
             f"to {problem['last_seen'][:16]} UTC.",
             f"Core builds: {problem['builds']}. Apps: {problem['apps']}. Profiles: {problem['profiles']}.", "",
             "## Messages (scrubbed; arguments are never recorded)"]
    lines += [f"- {s['ts'][:19]}: {s['message']}" + (f" (record: {s['ref']})" if s.get("ref") else "")
              for s in problem["samples"]]
    if problem["frames"]:
        lines += ["", "## Where it failed (innermost last)"] + [f"- {f}" for f in problem["frames"]]
    lines += ["", "## What to do", kind,
              "Reproduce it with a deterministic test on a fictional workspace (release.synthetic_workspace) "
              "before changing code; never use the live workspace to reproduce. Keep the fix to this problem. "
              "Open a pull request with the test and fix, and mention the signature. After the fix is deployed, "
              f"run `gizmo_problems.py mark {problem['signature']} fixed --note \"PR #…\"`; if it happens again "
              "it shows as regressed. If it is a correct refusal, mark it expected or wontfix with the reason."]
    if problem.get("note"):
        lines += ["", f"Earlier triage note: {problem['note']}"]
    return "\n".join(lines) + "\n"


def mark(sig, status, note=None, root=ROOT, now=None):
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    known = {signature(r) for r in rows(root)}
    state = load_state(root)
    if sig not in known and sig not in state["problems"]:
        raise ValueError(f"no problem with signature {sig}")
    state["problems"][sig] = {"status": status, "note": note,
                              "marked_at": (now or datetime.now(timezone.utc)).isoformat()}
    save_state(state, root)
    return state["problems"][sig]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("collect")
    listed = sub.add_parser("list")
    listed.add_argument("--days", type=int, default=14)
    listed.add_argument("--all", action="store_true", help="include fixed, wontfix and expected problems")
    listed.add_argument("--json", action="store_true")
    shown = sub.add_parser("brief")
    shown.add_argument("signature")
    marked = sub.add_parser("mark")
    marked.add_argument("signature")
    marked.add_argument("status", choices=STATUSES)
    marked.add_argument("--note")
    args = parser.parse_args()
    if args.command == "collect":
        found = collect()
        print(json.dumps({"collected": len(found), "by_source": dict(Counter(r["source"] for r in found))}))
    elif args.command == "list":
        found = problems(days=max(1, args.days), include_closed=args.all)
        sys.stdout.write(json.dumps(found, indent=2) + "\n" if args.json else as_table(found))
    elif args.command == "brief":
        match = [p for p in problems(days=0, include_closed=True) if p["signature"] == args.signature]
        if not match:
            sys.exit(f"no problem with signature {args.signature}")
        sys.stdout.write(brief(match[0]))
    else:
        try:
            print(json.dumps(mark(args.signature, args.status, args.note)))
        except ValueError as exc:
            sys.exit(str(exc))


if __name__ == "__main__":
    main()
