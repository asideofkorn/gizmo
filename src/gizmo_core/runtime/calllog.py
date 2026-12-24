"""Local call log: one JSON line per tool call, with secrets scrubbed, kept inside the workspace's .git.

The log lives at <git dir>/gizmo-core/calls-YYYY-MM.jsonl. It is never committed. Set GIZMO_CALL_LOG=off
to disable it. Writing the log never fails a tool call.
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import contextlib
import fcntl
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import uuid

SCHEMA = 1
RETENTION_MONTHS = 3  # The current month plus this many full months before it.
MAX_TEXT = 4000
RETURNED_LIMIT = 25
REDACTED = "[REDACTED]"
READ_TOOLS = {"get_context", "find_tasks", "list_tasks"}
WRITE_TOOLS = {"capture_entity", "correct_entity", "confirm_identity", "capture_file", "capture_task", "set_task_status", "update_task", "capture_input", "raise_input_trust", "withdraw_input",
               "withdraw_record", "correct_record", "capture_observation", "record_decision", "record_feedback",
               "propose_operation", "execute_operation", "report_outcome", "propose_improvement",
               "create_upload_link", "update_upload"}
ID_KEYS = ("task_id", "source_id", "item_id", "recipe_id", "proposal_id", "id")

_SENSITIVE_KEY = re.compile(r"(?i)(?:authorization|cookie|password|passwd|passphrase|pwd$|secret|token|"
                            r"api[_-]?key|apikey|private[_-]?key|access[_-]?key|credential)")
_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"(?i)\bauthorization:\s*basic\s+[A-Za-z0-9+/=]{8,}"),
]
_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_KEY_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_ASSIGNMENT = re.compile(
    r"(?i)([\"']?\b[A-Z0-9_]*(?:password|passwd|passphrase|secret|token|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|credentials?)\b[\"']?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|\S+)")
_URL_CREDENTIAL = re.compile(r"(://[^/\s:@]+:)[^@\s/]+@")
_HIGH_ENTROPY = re.compile(r"\b[A-Za-z0-9+/_-]{40,}\b")


def _private_keys(text):
    """Mask PEM private keys in linear time; an unterminated key masks the rest of the text."""
    out, position = [], 0
    for begin in _KEY_BEGIN.finditer(text):
        if begin.start() < position:
            continue
        out.append(text[position:begin.start()])
        end = _KEY_END.search(text, begin.end())
        out.append(REDACTED)
        if end is None:
            return "".join(out)
        position = end.end()
    out.append(text[position:])
    return "".join(out)


def _entropic(match):
    word = match.group()
    if re.fullmatch(r"[0-9a-f-]+", word):
        return word
    if re.search(r"[a-z]", word) and re.search(r"[A-Z]", word) and re.search(r"[0-9]", word):
        return REDACTED
    return word


def scrub_text(text):
    if "PRIVATE KEY-----" in text:
        text = _private_keys(text)
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _ASSIGNMENT.sub(lambda m: m.group(1) + REDACTED, text)
    text = _URL_CREDENTIAL.sub(lambda m: m.group(1) + REDACTED + "@", text)
    return _HIGH_ENTROPY.sub(_entropic, text)


def scrub(value):
    """Return a copy of value with credential-shaped strings and sensitive keys masked."""
    if isinstance(value, dict):
        return {k: (REDACTED if isinstance(k, str) and _SENSITIVE_KEY.search(k) else scrub(v))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    if isinstance(value, str):
        return scrub_text(value)
    return value


def _clip(value):
    if isinstance(value, dict):
        return {k: _clip(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clip(v) for v in value]
    if isinstance(value, str) and len(value) > MAX_TEXT:
        return value[:MAX_TEXT] + f"…[{len(value) - MAX_TEXT} more characters]"
    return value


def enabled():
    return os.environ.get("GIZMO_CALL_LOG", "on").strip().lower() not in {"off", "0", "false", "no"}


def git_dir(root):
    """The repository's common git dir (shared by linked worktrees), or None when root isn't in a repository."""
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             capture_output=True, text=True, check=False)
    except OSError:
        return None
    path = out.stdout.strip()
    return Path(path) if out.returncode == 0 and path else None


def folder_for(root):
    if (Path(root) / "postgres.json").is_file():
        return Path(root) / "telemetry"
    common = git_dir(root)
    return common / "gizmo-core" if common else None


@contextlib.contextmanager
def _locked(folder):
    """Serialize appends and rewrites across processes with an advisory lock file."""
    fd = os.open(Path(folder) / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _month_index(month):
    year, number = (int(part) for part in month.split("-"))
    return year * 12 + number - 1


def prune(folder, today=None, prefix="calls-"):
    """Delete monthly files older than the retention window."""
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    newest = _month_index(today[:7])
    for path in Path(folder).glob(f"{prefix}*.jsonl"):
        month = path.stem[len(prefix):]
        if re.fullmatch(r"\d{4}-\d{2}", month) and newest - _month_index(month) > RETENTION_MONTHS:
            path.unlink()


def _ids(rows):
    found = []
    for row in rows or []:
        if isinstance(row, dict):
            for key in ID_KEYS:
                if isinstance(row.get(key), str):
                    found.append(row[key])
                    break
    return found[:RETURNED_LIMIT]


def summarize(tool, arguments, result):
    """Counts, statuses and IDs that make a call's result reportable."""
    if not isinstance(result, dict):
        return {}
    summary = {}
    if tool == "discover":
        guidance = result.get("guidance") if isinstance(result.get("guidance"), dict) else {}
        requested = (arguments.get("domain") or "").strip().casefold() or None
        offered = set(result.get("domains") or []) | set(result.get("provisional_domains") or [])
        summary.update(domain_requested=requested, domains_routed=guidance.get("domains", []),
                       guidance_status=guidance.get("status"),
                       unsupported=bool(requested and requested not in offered | {"all", "inputs"}))
    elif tool in READ_TOOLS:
        matches = result.get("matches") or []
        summary.update(domain=arguments.get("domain"), status=result.get("status"), matches=len(matches),
                       truncated=bool(result.get("truncated")), returned=_ids(matches))
    elif tool in WRITE_TOOLS:
        inner = result.get("result") if isinstance(result.get("result"), dict) else result
        record = next((inner[k] for k in ID_KEYS if isinstance(inner.get(k), str)), None)
        summary.update(record=record, domain=arguments.get("domain") or inner.get("domain"),
                       revision_after=result.get("revision"))
    return summary


class CallLog:
    """Append scrubbed call lines for one server process (one session)."""

    def __init__(self, root, *, workspace, profile, core_version, client_label=None, clock=None):
        self.folder = folder_for(root) if enabled() else None
        self.active = self.folder is not None
        self.base = {"v": SCHEMA, "session": uuid.uuid4().hex[:16], "workspace": workspace,
                     "profile": profile, "core_version": core_version, "run": os.environ.get("GIZMO_RUN_ID") or None}
        self.client_label = client_label
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._warned = False
        self._pruned_month = None

    def write(self, event):
        if not self.active:
            return
        try:
            now = self.clock()
            line = {**self.base, "ts": now.strftime("%Y-%m-%dT%H:%M:%SZ"), **_clip(scrub(event))}
            data = json.dumps(line, ensure_ascii=True, default=str) + "\n"
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            month = now.strftime("%Y-%m")
            with _locked(self.folder):
                if self._pruned_month != month:
                    prune(self.folder, now.strftime("%Y-%m-%d"))
                    self._pruned_month = month
                fd = os.open(self.folder / f"calls-{month}.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    os.write(fd, data.encode("ascii"))
                finally:
                    os.close(fd)
        except Exception as exc:  # Logging must never break a tool call.
            if not self._warned:
                self._warned = True
                sys.stderr.write(json.dumps({"event": "call_log_unavailable", "error": type(exc).__name__}) + "\n")


def _strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


def _raw_lines(path):
    return path.read_text(encoding="utf-8").split("\n")


def forget(root, identifiers):
    """Delete logged lines where any string value equals one of the identifiers; return how many were removed.

    Files are rewritten atomically under the same lock that appends take, so concurrent writers lose nothing.
    """
    needles = {i for i in identifiers if isinstance(i, str) and i}
    folder = folder_for(root)
    if not needles or folder is None or not folder.is_dir():
        return 0
    removed = 0
    with _locked(folder):
        for path in folder.glob("calls-*.jsonl"):
            kept, dropped = [], 0
            for raw in _raw_lines(path):
                if not raw:
                    continue
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = None
                if parsed is not None and any(value in needles for value in _strings(parsed)):
                    dropped += 1
                else:
                    kept.append(raw)
            if dropped:
                temp = path.with_name(path.name + ".tmp")
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write("".join(line + "\n" for line in kept))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, path)
                removed += dropped
    return removed


def withdrawn_identifiers(state):
    """IDs and original operation IDs of withdrawn inputs and records, read from Core state."""
    found = set()
    for table in ("withdrawn_inputs", "withdrawn_records"):
        for key, tomb in (state.get(table) or {}).items():
            found.add(key)
            if isinstance(tomb, dict):
                found.update(v for k, v in tomb.items()
                             if k in ("operation_id", "source_id", "task_id") and isinstance(v, str))
                found.update(i for i in tomb.get("operations", []) if isinstance(i, str))
    return found


def read_lines(root, since=None):
    """Yield logged lines, optionally only those at or after an ISO timestamp."""
    folder = folder_for(root)
    paths = (list(folder.glob("calls-*.jsonl")) + list(folder.glob("metrics*.jsonl"))
             if folder is not None and folder.is_dir() else [])
    for path in sorted(paths):
        for raw in _raw_lines(path):
            try:
                line = json.loads(raw) if raw else None
            except ValueError:
                continue
            if isinstance(line, dict) and line.get("metric_schema") == 1:
                if isinstance(line.get("ts"), (int, float)):
                    line["ts"] = datetime.fromtimestamp(line["ts"], timezone.utc).isoformat()
                line = {**line, "event": "call", "duration_ms": line.get("dispatch_to_ready_ms"),
                        "matches": line.get("result_count"), "client": None,
                        "measurement_boundary": "sdk_dispatch_to_ready"}
            if isinstance(line, dict) and (since is None or line.get("ts", "") >= since):
                yield line


def since_timestamp(spec, now=None):
    """Turn '30d', '12h' or 'all' into an ISO lower bound (None for all)."""
    if spec in (None, "all"):
        return None
    match = re.fullmatch(r"(\d+)([dh])", spec)
    if not match:
        raise ValueError("Use --since like 30d, 12h or all.")
    amount, unit = int(match.group(1)), match.group(2)
    now = now or datetime.now(timezone.utc)
    start = now - (timedelta(days=amount) if unit == "d" else timedelta(hours=amount))
    return start.strftime("%Y-%m-%dT%H:%M:%SZ")


def _percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def stats(lines, run=None):
    """Aggregate call lines into usage numbers. With run, limit to one eval run and include its sequence."""
    calls = [l for l in lines if l.get("event") == "call" and (run is None or l.get("run") == run)]
    reads_status, reads_domain = Counter(), defaultdict(Counter)
    durations = defaultdict(list)
    unsupported = Counter()
    writes = Counter()
    for call in calls:
        tool = call.get("tool")
        if isinstance(call.get("duration_ms"), (int, float)):
            durations[tool].append(float(call["duration_ms"]))
        if tool in READ_TOOLS and call.get("status"):
            reads_status[call["status"]] += 1
            reads_domain[call.get("domain") or "all"][call["status"]] += 1
        if tool == "discover" and call.get("unsupported"):
            unsupported[call.get("domain_requested") or "unknown"] += 1
        if tool in WRITE_TOOLS:
            writes["total"] += 1
            writes["replayed"] += bool(call.get("replayed"))
            writes["refused"] += call.get("outcome") == "error"
    result = {
        "calls": len(calls),
        "sessions": len({c.get("session") for c in calls}),
        "by_client": dict(sorted(Counter(c.get("client") or "unknown" for c in calls).items())),
        "by_tool": dict(sorted(Counter(c.get("tool") for c in calls).items())),
        "errors": dict(sorted(Counter(c.get("error_category") or "unknown"
                                      for c in calls if c.get("outcome") == "error").items())),
        "reads": {"by_status": dict(sorted(reads_status.items())),
                  "by_domain": {d: dict(sorted(c.items())) for d, c in sorted(reads_domain.items())}},
        "unsupported_domains": dict(sorted(unsupported.items())),
        "writes": {"total": writes["total"], "replayed": writes["replayed"], "refused": writes["refused"]},
        "latency_ms": {tool: {"median": round(statistics.median(v), 1), "p95": round(_percentile(v, 0.95), 1)}
                       for tool, v in sorted(durations.items())},
    }
    if run is not None:
        keys = ("ts", "tool", "outcome", "status", "matches", "returned", "record", "replayed", "error_category")
        result["run"] = run
        result["sequence"] = [{k: c[k] for k in keys if k in c} for c in calls]
    return result


def _table(counts, header):
    if not counts:
        return "_None._\n"
    rows = "".join(f"| {key} | {value} |\n" for key, value in counts.items())
    return f"| {header} | Calls |\n| --- | --- |\n{rows}"


def render(stats_result, title="Gizmo usage"):
    reads = stats_result["reads"]
    domain_rows = "".join(f"| {domain} | " + ", ".join(f"{s}: {n}" for s, n in counts.items()) + " |\n"
                          for domain, counts in reads["by_domain"].items())
    latency_rows = "".join(f"| {tool} | {v['median']} | {v['p95']} |\n"
                           for tool, v in stats_result["latency_ms"].items())
    writes = stats_result["writes"]
    parts = [
        f"# {title}\n",
        f"{stats_result['calls']} calls in {stats_result['sessions']} sessions.\n",
        "## By client\n", _table(stats_result["by_client"], "Client"),
        "## By tool\n", _table(stats_result["by_tool"], "Tool"),
        "## Reads\n", _table(reads["by_status"], "Status"),
        ("| Domain | Statuses |\n| --- | --- |\n" + domain_rows) if domain_rows else "",
        "## Unsupported domains asked for\n", _table(stats_result["unsupported_domains"], "Domain"),
        "## Writes\n", f"{writes['total']} writes: {writes['replayed']} retries recognised, "
                       f"{writes['refused']} refused.\n",
        "## Errors\n", _table(stats_result["errors"], "Error"),
        "## Latency (ms)\n", ("| Tool | Median | 95th percentile |\n| --- | --- | --- |\n" + latency_rows)
        if latency_rows else "_None._\n",
    ]
    if "sequence" in stats_result:
        steps = "".join(f"{i}. {c.get('tool')} — {c.get('outcome')}"
                        + (f", {c['status']}" if c.get("status") else "")
                        + (f", {c['matches']} matches" if "matches" in c else "")
                        + (" (retry)" if c.get("replayed") else "") + "\n"
                        for i, c in enumerate(stats_result["sequence"], 1))
        parts += [f"## Run {stats_result['run']}\n", steps or "_No calls._\n"]
    return "\n".join(parts)


def write_report(stats_result, out, stamp=None):
    """Write a Markdown and a JSON report; return their paths."""
    stamp = stamp or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    name = f"gizmo-run-{stats_result['run']}-{stamp}" if stats_result.get("run") else f"gizmo-usage-{stamp}"
    out = Path(out)
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    md, js = out / f"{name}.md", out / f"{name}.json"
    md.write_text(render(stats_result), encoding="utf-8")
    js.write_text(json.dumps(stats_result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return [str(md), str(js)]
