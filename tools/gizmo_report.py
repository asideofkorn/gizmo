#!/usr/bin/env python3
"""How well Gizmo and its workers ran: daily rollups of tool-call metrics and a readable report.

  gizmo_report.py rollup            fold per-call metrics into per-day summaries kept for 90 days
  gizmo_report.py report [--days 7] [--json]

Reads only local operational files: each profile's telemetry/metrics*.jsonl (per-call timings,
content-free, kept 7 days by Core), the coordinator log, the worker dispatch ledger and the backup
log. Writes only telemetry/metrics-daily.jsonl next to each profile's metrics. Nothing here goes into
the Gizmo workspace itself, and nothing runs inside a Gizmo call.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import sys

ROOT = Path(os.environ.get("GIZMO_LOCAL_ROOT", "~/.gizmo/local-postgres")).expanduser()
KEEP_DAYS = 90
DAILY = "metrics-daily.jsonl"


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


def report(root=ROOT, days=7, today=None):
    today = today or date.today()
    start = (today - timedelta(days=days - 1)).isoformat()
    rollup(root, today)
    calls = defaultdict(lambda: {"calls": 0, "errors": Counter(), "p50": [], "p95": [], "max": 0})
    apps, builds, total, failed = Counter(), Counter(), 0, 0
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
        violations += 0 if row.get("model_pin_honoured", True) else 1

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
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("rollup")
    shown = sub.add_parser("report")
    shown.add_argument("--days", type=int, default=7)
    shown.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.command == "rollup":
        print(json.dumps({"daily_rows": rollup()}))
        return
    data = report(days=max(1, args.days))
    sys.stdout.write(json.dumps(data, indent=2) + "\n" if args.json else as_text(data))


if __name__ == "__main__":
    main()
