#!/usr/bin/env python3
"""Failed Gizmo calls, grouped into problems an agent or person can pick up and fix.

  gizmo_problems.py list [--days 14] [--all] [--json]   open problems, most frequent first
  gizmo_problems.py brief SIGNATURE                     a self-contained fix brief for one problem
  gizmo_problems.py mark SIGNATURE STATUS [--note ...]  fixed | wontfix | expected | open

Core writes one row per failed tool call to each profile's telemetry/problems-YYYY-MM.jsonl: the
scrubbed error message and the Core frames where it failed, never the call's arguments. Problems with
the same tool, error type and message (IDs and numbers removed) share a signature. Triage decisions
live in problems/state.json under the local root. A problem marked fixed that happens again after
the mark is shown as regressed. Reads only local files; nothing here runs inside a Gizmo call.
"""
import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(os.environ.get("GIZMO_LOCAL_ROOT", "~/.gizmo/local-postgres")).expanduser()
STATUSES = ("open", "fixed", "wontfix", "expected")
SAMPLES = 3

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
                yield row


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
            "signature": sig, "tool": row.get("tool"), "error_category": row.get("error_category"),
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
            entry["samples"].append({"ts": row["ts"], "message": row.get("message"), "request_id": row.get("request_id")})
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


def problems(root=ROOT, days=14, include_closed=False, today=None):
    today = today or date.today()
    since = (datetime.combine(today - timedelta(days=days - 1), datetime.min.time()).astimezone(timezone.utc).isoformat()
             if days else None)
    found = group(rows(root), load_state(root), since)
    return [p for p in found if include_closed or p["status"] in {"open", "regressed"}]


def summary(root=ROOT, days=7, today=None):
    found = problems(root, days, include_closed=True, today=today)
    statuses = Counter(p["status"] for p in found)
    return {"open": statuses["open"], "regressed": statuses["regressed"], "closed": sum(
        statuses[s] for s in ("fixed", "wontfix", "expected")), "failed_calls": sum(
        p["count"] for p in found if p["status"] in {"open", "regressed"}),
        "top": [{k: p[k] for k in ("signature", "tool", "error_category", "count", "pattern")}
                for p in found if p["status"] in {"open", "regressed"}][:5]}


def as_table(found):
    if not found:
        return "No open problems.\n"
    lines = ["| Signature | Status | Calls | Tool | Error | Last seen | Pattern |", "|---|---|---:|---|---|---|---|"]
    for p in found:
        pattern = p["pattern"].replace("|", "\\|")
        lines.append(f"| {p['signature']} | {p['status']} | {p['count']} | {p['tool']} | {p['error_category']} "
                     f"| {p['last_seen'][:16]} | {pattern[:120]} |")
    return "\n".join(lines) + "\n"


def brief(problem):
    """Instructions for a coding session that fixes one problem; it carries no workspace content."""
    category = problem["error_category"]
    kind = ("The server rejected the call's arguments before any Core code ran. Decide whether the tool's "
            "description, parameter names or guidance led the app to call it wrongly, and fix that." if category == "invalid_request"
            else "A Core handler raised this error. Decide whether it is a defect, an unclear message that led the "
            "app astray, or a correct refusal the app should have avoided, and fix the cause.")
    lines = [f"# Gizmo problem {problem['signature']}: {problem['tool']} ({category})", "",
             f"Status: {problem['status']}. {problem['count']} failed calls from {problem['first_seen'][:16]} "
             f"to {problem['last_seen'][:16]} UTC.",
             f"Core builds: {problem['builds']}. Apps: {problem['apps']}. Profiles: {problem['profiles']}.", "",
             "## Messages (scrubbed; arguments are never recorded)"]
    lines += [f"- {s['ts'][:19]}: {s['message']}" for s in problem["samples"]]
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
    if args.command == "list":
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
