#!/usr/bin/env python3
"""How well Gizmo and its workers ran: daily rollups of tool-call metrics and a readable report.

  gizmo_report.py rollup            fold per-call metrics into per-day summaries kept for 90 days
  gizmo_report.py report [--days 7] [--json] [--no-github]

Reads local operational files: each profile's telemetry/metrics*.jsonl (per-call timings,
content-free, kept 7 days by Core), the coordinator log, the worker dispatch ledger, the backup
log, and for the Flow section the deploy and review logs and problem triage. The report command also
reads this repository's pull requests from GitHub for lead times (--no-github skips that). Writes only
telemetry/metrics-daily.jsonl next to each profile's metrics and the problem collector's files. Nothing
here goes into the Gizmo workspace itself, and nothing runs inside a Gizmo call.

Flow: how changes move from a pull request to the live server. Deploys per day; lead time from PR
opened to merged to deployed (a deploy covers every PR merged up to the commit it shipped; merges that
change no runtime file are counted apart); review pass rate and the wait from PR opened to its first
verdict; how long PRs wait for the owner (unlabelled PRs, and PRs the gate held); the change-failure
rate (rollbacks per deploy) and time to restore (deploy to rollback); and time from a problem's first
occurrence to the deploy that marked it fixed. Durations are medians in hours.

Invariants: the violation count from the latest `gizmo_invariants.py check --save`, when its result file
(invariants/latest.json) exists. The section is left out otherwise.

Writes: writes attempted and write conflicts (writes the store refused because the workspace moved under
them, counted once per write; of those, the ones the PostgreSQL per-record check refused), from the
per-call metric counts, and the conflict rate. A write refused because its expected revision is not in this
workspace's history (one from another Gizmo workspace) is counted apart, not as a conflict. Also the number of distinct agents and sessions that wrote
in the period, counted from the writer each write stored, read through the reader profile (WORKSPACE).
Counts only: no agent or session value, operation ID or record content is shown.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(os.environ.get("GIZMO_LOCAL_ROOT", "~/.gizmo/local-postgres")).expanduser()
KEEP_DAYS = 90
DAILY = "metrics-daily.jsonl"
REPOSITORY = "asideofkorn/gizmo"
LABEL = "agent-ready"
WORKSPACE = ROOT / "runtime" / "profiles" / "reader"
WRITE_COUNTS = ("write_attempts", "write_conflicts", "write_conflicts_per_record", "write_unknown_revision")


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


def _local_day(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return None


def _pct(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(fraction * len(ordered)))], 1)


def _telemetry_dirs(root):
    return sorted(p for p in (root / "runtime" / "profiles").glob("*/telemetry") if p.is_dir())


def summarize_calls(rows):
    """Per (day, profile, tool) summaries of raw metric rows."""
    groups = defaultdict(list)
    for row in rows:
        day = _local_day(row.get("ts"))
        if day:
            groups[(day, row.get("profile"), row.get("tool"))].append(row)
    out = {}
    for (day, profile, tool), items in groups.items():
        times = [((r.get("inclusive_ms") or {}).get("handler") or r.get("dispatch_to_ready_ms") or 0) for r in items]
        sizes = [r.get("tool_result_bytes") for r in items if isinstance(r.get("tool_result_bytes"), int)]
        out[(day, profile, tool)] = {
            "day": day, "profile": profile, "tool": tool, "calls": len(items),
            "errors": dict(Counter(r.get("error_category") or r.get("outcome") for r in items if r.get("outcome") != "ok")),
            "p50_ms": _pct(times, 0.5), "p95_ms": _pct(times, 0.95), "max_ms": round(max(times), 1) if times else None,
            "avg_result_bytes": round(sum(sizes) / len(sizes)) if sizes else None,
            "apps": dict(Counter(r.get("app") or "unknown" for r in items)),
            "builds": dict(Counter(r.get("core_build") or r.get("version") or "unknown" for r in items)),
            "writes": {name: sum(int((r.get("counts") or {}).get(name) or 0) for r in items) for name in WRITE_COUNTS},
        }
    return out


def rollup(root=ROOT, today=None):
    """Merge raw metrics into each profile's daily file; never replace a day with less data."""
    today = today or date.today()
    oldest = (today - timedelta(days=KEEP_DAYS)).isoformat()
    written = 0
    for folder in _telemetry_dirs(root):
        raw = [row for name in ("metrics.previous.jsonl", "metrics.jsonl") for row in _lines(folder / name)]
        fresh = summarize_calls(raw)
        kept = {(r["day"], r.get("profile"), r.get("tool")): r for r in _lines(folder / DAILY) if r.get("day")}
        for key, summary in fresh.items():
            if key not in kept or summary["calls"] >= kept[key].get("calls", 0):
                kept[key] = summary
        rows = sorted((r for r in kept.values() if r["day"] >= oldest), key=lambda r: (r["day"], str(r["profile"]), str(r["tool"])))
        target = folder / DAILY
        temporary = target.with_suffix(".tmp")
        temporary.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        written += len(rows)
    return written


def _merge(counter, mapping):
    for key, value in (mapping or {}).items():
        counter[key] += value


def _when(stamp):
    try:
        value = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.astimezone()


def _hours(seconds_list):
    middle = _pct(seconds_list, 0.5)
    return round(middle / 3600, 2) if middle is not None else None


def github_pulls(repository=REPOSITORY):
    """This repository's recent pull requests, or None when GitHub can't be reached."""
    fields = "number,createdAt,mergedAt,closedAt,state,labels,mergeCommit,author"
    try:
        out = subprocess.run(["gh", "pr", "list", "--repo", repository, "--state", "all", "--limit", "200",
                              "--json", fields], capture_output=True, text=True, check=True, timeout=60).stdout
        return json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def flow(root=ROOT, start=None, end=None, pulls=None, now=None):
    """Flow metrics for local days start..end (ISO dates). pulls=None means GitHub data wasn't read."""
    now = now or datetime.now().astimezone()
    def in_window(stamp):
        day = _local_day(stamp)
        return bool(day) and start <= day <= end

    deploy_log = [r for r in _lines(root / "deploy" / "deploy-log.jsonl") if _when(r.get("time"))]
    deployed = [r for r in deploy_log if r.get("event") == "deployed"]
    per_day = Counter(_local_day(r["time"]) for r in deployed if in_window(r["time"]))
    window_deploys = [r for r in deployed if in_window(r["time"])]
    rollbacks = [r for r in deploy_log if r.get("event") == "rolled_back" and in_window(r["time"])]
    restore = []
    for rollback in rollbacks:
        shipped = [d for d in deployed if d.get("release") == rollback.get("release")
                   and _when(d["time"]) <= _when(rollback["time"])]
        if shipped:
            restore.append((_when(rollback["time"]) - _when(shipped[-1]["time"])).total_seconds())

    review_log = list(_lines(root / "review" / "review-log.jsonl"))
    verdicts = [r for r in review_log if r.get("event") == "reviewed" and in_window(r.get("time"))]
    first_verdict, held_prs = {}, set()
    for row in review_log:
        if row.get("event") == "reviewed" and row.get("pr") is not None:
            first_verdict.setdefault(row["pr"], _when(row.get("time")))
        if row.get("event") == "held_for_owner":
            held_prs.add(row.get("pr"))

    out = {
        "deploys": {"total": len(window_deploys), "per_day": round(len(window_deploys) / max(1, (date.fromisoformat(end) - date.fromisoformat(start)).days + 1), 2),
                    "by_day": dict(sorted(per_day.items()))},
        "change_failure": {"rollbacks": len(rollbacks),
                           "rate": round(len(rollbacks) / len(window_deploys), 3) if window_deploys else None,
                           "time_to_restore_hours": _hours(restore)},
        "review": {"verdicts": len(verdicts), "passed": sum(1 for r in verdicts if r.get("verdict") == "pass"),
                   "pass_rate": round(sum(1 for r in verdicts if r.get("verdict") == "pass") / len(verdicts), 3) if verdicts else None,
                   "no_verdict": sum(1 for r in review_log if r.get("event") == "review_failed" and in_window(r.get("time"))),
                   "wait_hours": None},
        "lead_time": None, "owner_wait": None,
        "problem_to_fix": _problem_to_fix(root, start, end),
    }
    if pulls is None:
        out["github"] = "not read"
        return out
    out["github"] = "read"
    merged = sorted((p for p in pulls if p.get("mergedAt")), key=lambda p: p["mergedAt"])
    by_sha = {(p.get("mergeCommit") or {}).get("oid", "")[:7]: p for p in merged if p.get("mergeCommit")}
    shipped_at, no_runtime = {}, set()
    covered = 0
    for row in deploy_log:
        if row.get("event") not in {"deployed", "skipped_no_runtime_change"}:
            continue
        sha = (row.get("release") or "").removeprefix("gizmo-") if row["event"] == "deployed" else str(row.get("commit") or "")[:7]
        pr = by_sha.get(sha[:7])
        limit = _when(pr["mergedAt"]) if pr else _when(row["time"])
        while covered < len(merged) and _when(merged[covered]["mergedAt"]) <= limit:
            number = merged[covered]["number"]
            if row["event"] == "deployed":
                shipped_at[number] = _when(row["time"])
            else:
                no_runtime.add(number)
            covered += 1
    opened_to_merged, merged_to_deployed, opened_to_deployed = [], [], []
    for p in merged:
        if not in_window(p["mergedAt"]):
            continue
        opened, merged_at = _when(p["createdAt"]), _when(p["mergedAt"])
        opened_to_merged.append((merged_at - opened).total_seconds())
        if p["number"] in shipped_at:
            merged_to_deployed.append((shipped_at[p["number"]] - merged_at).total_seconds())
            opened_to_deployed.append((shipped_at[p["number"]] - opened).total_seconds())
    out["lead_time"] = {"merged_prs": len(opened_to_merged), "opened_to_merged_hours": _hours(opened_to_merged),
                        "merged_to_deployed_hours": _hours(merged_to_deployed),
                        "opened_to_deployed_hours": _hours(opened_to_deployed),
                        "deployed_prs": len(merged_to_deployed),
                        "no_runtime_change_prs": sum(1 for p in merged if in_window(p["mergedAt"]) and p["number"] in no_runtime),
                        "not_yet_deployed_prs": sum(1 for p in merged if in_window(p["mergedAt"])
                                                    and p["number"] not in shipped_at and p["number"] not in no_runtime)}
    waits = [(first_verdict[p["number"]] - _when(p["createdAt"])).total_seconds() for p in pulls
             if p["number"] in first_verdict and in_window(p["createdAt"]) and first_verdict[p["number"]]]
    out["review"]["wait_hours"] = _hours(waits)
    owner = [p for p in pulls if p["number"] in held_prs or not any(l.get("name") == LABEL for l in p.get("labels") or [])]
    done = [(_when(p["mergedAt"]) - _when(p["createdAt"])).total_seconds() for p in owner
            if p.get("mergedAt") and in_window(p["mergedAt"])]
    waiting = [(now - _when(p["createdAt"])).total_seconds() for p in owner if p.get("state") == "OPEN"]
    out["owner_wait"] = {"merged_prs": len(done), "opened_to_merged_hours": _hours(done),
                         "open_prs_waiting": len(waiting), "oldest_open_hours": round(max(waiting) / 3600, 2) if waiting else None}
    return out


def _problem_to_fix(root, start, end):
    """Problems a deploy marked fixed in the window: first occurrence to that deploy."""
    import gizmo_problems
    spans = []
    for p in gizmo_problems.problems(root, days=0, include_closed=True, gather=False):
        marked, first = _when(p.get("marked_at")), _when(p.get("first_seen"))
        if (p["status"] in {"fixed", "regressed"} and marked and first and str(p.get("note") or "").startswith("deployed")
                and start <= marked.astimezone().date().isoformat() <= end):
            spans.append((marked - first).total_seconds())
    return {"fixed": len(spans), "first_seen_to_fix_deployed_hours": _hours(spans)}


def invariants(root=ROOT):
    """The latest invariant check's counts, or None when no check has saved a result."""
    try:
        saved = json.loads((root / "invariants" / "latest.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict):
        return None
    return {key: saved.get(key) for key in ("checked_at", "violations", "by_invariant")}


def _utc_start(day):
    """Local midnight at the start of day, as the ISO 8601 UTC text the stores' writer["at"] uses."""
    moment = datetime.combine(date.fromisoformat(day), time()).astimezone().astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def writers(workspace, since):
    """How many distinct agents and sessions wrote at or after since, from every scope's stored writers.

    When the workspace can't be read (Gizmo not installed in this interpreter, no reader profile, no database
    in this environment), {"unread": <error type>}: the type only, since an error's message may carry a path
    or connection string. Unknown values are counted apart, never as an agent or session."""
    try:
        import gizmo_core
        backend = gizmo_core.load("backend")
        found = [w for scope in ("core", "evolution", "work")
                 for w in backend.open_store(workspace, scope, role="reader").writers(since)]
    except Exception as error:
        return {"unread": type(error).__name__}
    agents = {(w.get("agent"), w.get("agent_source")) for w in found if w.get("agent_source") in ("server", "caller")}
    sessions = {(w.get("session"), w.get("session_source")) for w in found if w.get("session_source") in ("server", "caller")}
    return {"writes": len(found), "agents": len(agents), "sessions": len(sessions),
            "unknown_agent": sum(1 for w in found if w.get("agent_source") not in ("server", "caller")),
            "unknown_session": sum(1 for w in found if w.get("session_source") not in ("server", "caller")),
            "by_agent_source": dict(Counter(w.get("agent_source") if w.get("agent_source") in ("server", "caller")
                                            else "unknown" for w in found))}


def report(root=ROOT, days=7, today=None, pulls=None, workspace=None):
    today = today or date.today()
    start = (today - timedelta(days=days - 1)).isoformat()
    rollup(root, today)
    calls = defaultdict(lambda: {"calls": 0, "errors": Counter(), "p50": [], "p95": [], "max": 0})
    apps, builds, writes, total, failed = Counter(), Counter(), Counter(), 0, 0
    for folder in _telemetry_dirs(root):
        for row in _lines(folder / DAILY):
            if row.get("day", "") < start:
                continue
            entry = calls[row["tool"]]
            entry["calls"] += row["calls"]
            _merge(entry["errors"], row.get("errors"))
            entry["p50"].append(row.get("p50_ms") or 0)
            entry["p95"].append(row.get("p95_ms") or 0)
            entry["max"] = max(entry["max"], row.get("max_ms") or 0)
            _merge(apps, row.get("apps"))
            _merge(builds, row.get("builds"))
            _merge(writes, row.get("writes"))
            total += row["calls"]
            failed += sum((row.get("errors") or {}).values())
    tools = [{"tool": tool, "calls": e["calls"], "errors": dict(e["errors"]),
              "typical_ms": round(max(e["p50"]), 1) if e["p50"] else None,
              "slow_ms": round(max(e["p95"]), 1) if e["p95"] else None, "max_ms": e["max"]}
             for tool, e in sorted(calls.items(), key=lambda kv: -kv[1]["calls"])]

    coordinator = Counter()
    coordinator_workers, coordinator_seconds = 0, []
    for row in _lines(root / "workers" / "runs" / "coordinator-log.jsonl"):
        if (_local_day(row.get("started_at") or row.get("time")) or "") < start:
            continue
        coordinator[row.get("status")] += 1
        coordinator_workers += row.get("dispatches_this_run") or 0
        if row.get("wall_seconds"):
            coordinator_seconds.append(row["wall_seconds"])

    workers = defaultdict(Counter)
    worker_seconds, tokens, cost, violations = [], Counter(), 0.0, 0
    for record in (root / "workers" / "ledger").glob("*/dispatch.json"):
        try:
            row = json.loads(record.read_text())
        except (OSError, ValueError):
            continue
        if (_local_day(row.get("started_at")) or "") < start or str(row.get("status", "")).startswith("refused"):
            continue
        workers[row.get("role")][row.get("status")] += 1
        if row.get("wall_seconds"):
            worker_seconds.append(row["wall_seconds"])
        _merge(tokens, row.get("tokens"))
        cost += row.get("cost_usd_list_estimate") or 0
        violations += 1 if row.get("model_pin_honoured") is False else 0

    backups = [r for r in _lines(root / "backups" / "backup-log.jsonl") if (_local_day(r.get("time")) or "") >= start]
    import gizmo_problems
    return {
        "period": {"from": start, "to": today.isoformat(), "days": days},
        "gizmo_calls": {"total": total, "errors": failed, "by_tool": tools, "apps": dict(apps), "core_builds": dict(builds)},
        "coordinator": {"runs": dict(coordinator), "workers_started": coordinator_workers,
                        "typical_seconds": _pct(coordinator_seconds, 0.5)},
        "workers": {"by_role": {role: dict(c) for role, c in workers.items()},
                    "typical_seconds": _pct(worker_seconds, 0.5), "tokens": dict(tokens),
                    "cost_usd_list_estimate": round(cost, 2), "model_pin_violations": violations},
        "backups": {"runs": len(backups), "failed": sum(1 for b in backups if b.get("status") != "ok"),
                    "last": backups[-1].get("backup") if backups else None},
        "problems": gizmo_problems.summary(root, days, today),
        "flow": flow(root, start, today.isoformat(), pulls),
        "invariants": invariants(root),
        "writes": {"attempted": writes["write_attempts"], "conflicts": writes["write_conflicts"],
                   "per_record_conflicts": writes["write_conflicts_per_record"],
                   "unknown_revision": writes["write_unknown_revision"],
                   "conflict_rate": round(writes["write_conflicts"] / writes["write_attempts"], 4)
                   if writes["write_attempts"] else None,
                   "writers": writers(workspace or (WORKSPACE if root == ROOT else root / "runtime" / "profiles" / "reader"),
                                      _utc_start(start))},
    }


def as_text(data):
    p, g, c, w, b, pr = (data["period"], data["gizmo_calls"], data["coordinator"], data["workers"], data["backups"],
                         data["problems"])
    lines = [f"# Gizmo report: {p['from']} to {p['to']}", "",
             f"## Gizmo calls: {g['total']} ({g['errors']} errors)",
             f"Apps: {g['apps'] or 'none'}. Core builds: {g['core_builds'] or 'none'}.", "",
             "| Tool | Calls | Errors | Typical ms | Slow (p95) ms | Max ms |", "|---|---:|---|---:|---:|---:|"]
    for t in g["by_tool"][:15]:
        lines.append(f"| {t['tool']} | {t['calls']} | {t['errors'] or ''} | {t['typical_ms']} | {t['slow_ms']} | {t['max_ms']} |")
    lines += ["", f"## Coordinator: {sum(c['runs'].values())} runs",
              f"By result: {c['runs'] or 'none'}. Workers started: {c['workers_started']}. Typical run: {c['typical_seconds']} s.",
              "", "## Workers",
              f"By role and result: {w['by_role'] or 'none'}. Typical run: {w['typical_seconds']} s.",
              f"Tokens: {w['tokens'] or 'not recorded'}. Estimated cost at API list prices: ${w['cost_usd_list_estimate']}.",
              f"Model pin violations: {w['model_pin_violations']}.",
              "", f"## Backups: {b['runs']} runs, {b['failed']} failed; last {b['last']}",
              "", f"## Problems: {pr['open']} open, {pr['regressed']} regressed, {pr['closed']} closed "
                  f"({pr['failed_calls']} failed calls still open)"]
    lines += [f"- {t['signature']} {t['tool']} {t['error_category']} ×{t['count']}: {t['pattern'][:100]}" for t in pr["top"]]
    if pr["top"]:
        lines.append("Details and a fix brief: `gizmo_problems.py brief <signature>`.")
    lines += flow_text(data["flow"])
    lines += invariants_text(data.get("invariants"))
    lines += writes_text(data.get("writes"))
    return "\n".join(lines) + "\n"


def writes_text(w):
    if not w:
        return []
    lines = ["", f"## Writes: {w['attempted']} attempted, {w['conflicts']} conflicts (rate {w['conflict_rate']}); "
                 f"{w['per_record_conflicts']} refused by the per-record check"]
    if w.get("unknown_revision"):
        lines.append(f"Refused as not a revision of this workspace (not conflicts): {w['unknown_revision']}.")
    who = w.get("writers")
    if who is None or "unread" in who:
        lines.append(f"Writers: the workspace wasn't read ({(who or {}).get('unread', 'not attempted')}).")
    else:
        lines.append(f"Writers: {who['agents']} agents and {who['sessions']} sessions over {who['writes']} stored writes "
                     f"({who['unknown_agent']} with no known agent, {who['unknown_session']} with no known session). "
                     f"Agent source: {who['by_agent_source'] or 'none'}.")
    return lines


def invariants_text(checked):
    if not checked:
        return []
    named = {name: count for name, count in (checked.get("by_invariant") or {}).items() if count}
    return ["", f"## Invariants: {checked.get('violations')} violations (checked {checked.get('checked_at')})"] + (
        [f"By invariant: {named}. Details: `gizmo_invariants.py check`."] if named else [])


def flow_text(f):
    d, c, r, fix = f["deploys"], f["change_failure"], f["review"], f["problem_to_fix"]
    lines = ["", "## Flow", f"Deploys: {d['total']} ({d['per_day']} a day). Rollbacks: {c['rollbacks']} "
             f"(change-failure rate {c['rate']}); time to restore {c['time_to_restore_hours']} h.",
             f"Reviews: {r['verdicts']} verdicts, {r['passed']} passed (pass rate {r['pass_rate']}), {r['no_verdict']} "
             f"without a verdict; PR opened to first verdict {r['wait_hours']} h.",
             f"Problems fixed by a deploy: {fix['fixed']}; first seen to fix deployed {fix['first_seen_to_fix_deployed_hours']} h."]
    if f["github"] != "read":
        lines.append("Lead time and owner wait need GitHub, which wasn't read.")
        return lines
    lead, owner = f["lead_time"], f["owner_wait"]
    lines += [f"Lead time for {lead['merged_prs']} merged PRs: opened to merged {lead['opened_to_merged_hours']} h, merged to "
              f"deployed {lead['merged_to_deployed_hours']} h, opened to deployed {lead['opened_to_deployed_hours']} h "
              f"({lead['deployed_prs']} deployed, {lead['no_runtime_change_prs']} with no runtime change, "
              f"{lead['not_yet_deployed_prs']} not yet deployed).",
              f"Waiting for the owner: {owner['merged_prs']} merged PRs, opened to merged {owner['opened_to_merged_hours']} h; "
              f"{owner['open_prs_waiting']} open now, oldest {owner['oldest_open_hours']} h."]
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("rollup")
    shown = sub.add_parser("report")
    shown.add_argument("--days", type=int, default=7)
    shown.add_argument("--json", action="store_true")
    shown.add_argument("--no-github", action="store_true", help="skip reading pull requests for lead times")
    args = parser.parse_args()
    if args.command == "rollup":
        print(json.dumps({"daily_rows": rollup()}))
        return
    data = report(days=max(1, args.days), pulls=None if args.no_github else github_pulls())
    sys.stdout.write(json.dumps(data, indent=2) + "\n" if args.json else as_text(data))


if __name__ == "__main__":
    main()
