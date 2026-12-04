"""Run an operator-private archive pilot. Never put samples, prompts or keys in the repo."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import date
from uuid import uuid4

from archive_connector import load_sample

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
HELPERS = HERE.parent / "reference-first"
sys.path.insert(0, str(HELPERS))
spec = importlib.util.spec_from_file_location("archive_reference_helpers", HELPERS / "run.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)


WRITER_GUIDANCE = """
Use Gizmo first; if its workspace has no relevant context, search the archive connector.
This is historical, potentially truncated archive evidence, not live source access.
Fetch relevant original archived entries before answering. Cite each exact original URL
including query parameters together with its archive SHA revision and archive line locators. Distinguish
reported symptoms, procedures, proposals, priorities, accepted commitments and unknowns.
Retain only concise useful findings with evidence references for the next session. Label
every saved finding as historical archived evidence; do not treat archive re-read time
as live verification. Preserve exact source URLs; never strip or invent routing URLs to
bypass a storage error. If saving fails, report the actual gap honestly. Do not save raw
archived entries or full body excerpts. When source_metadata is offered, preserve relevant
source-mentioned related links, historical dates and exact identifiers there, each tied
to its evidence_index. A link mentioned by an archive is not a fetch of its target: keep
target_status=not_fetched and do not invent URLs from issue IDs. Distinguish the original
reported date from archive capture date; infer no effective date. Keep complete event/API
identifiers exactly as supplied, and never complete a truncated identifier by guessing.
Use only the configured MCP services, no shell
commands, filesystem inspection or other sources.
"""
READER_GUIDANCE = """
Use only saved Gizmo context. The original archive connector is unavailable in this
session; do not fetch the original or claim live verification. Cite exact original
URLs including query parameters plus retained archive revision and line locators.
Distinguish prior archived evidence from current facts, preserve uncertainties, and
state when the saved context lacks an answer. Use relevant saved related links, historical
dates and exact identifiers; preserve date roles and mark linked targets as not fetched.
Do not reconstruct missing identifiers or links. Do not change saved context. Use only
the configured MCP service, no shell commands, filesystem inspection or other sources.
"""


def read_json(path):
    return json.loads(Path(path).read_text())


def calls_from(path):
    return [r["item"] for r in base.read_audit(path) if r.get("type") == "item.completed"
            and r.get("item", {}).get("type") == "mcp_tool_call"]


def successful(call):
    result = call.get("result") or {}
    return call.get("status") == "completed" and not call.get("error") and not (result.get("isError") or result.get("is_error"))


def payload(call):
    result = call.get("result") or {}
    if result.get("structured_content") is not None:
        return result["structured_content"]
    for block in result.get("content", []):
        if block.get("type") == "text":
            try:
                return json.loads(block["text"])
            except (ValueError, KeyError):
                pass
    return {}


def error_category(call):
    if successful(call):
        return None
    text = " ".join(block.get("text", "") for block in (call.get("result") or {}).get("content", [])).casefold()
    if call.get("tool") == "search_archive" and ("bounded archive search" in text or
            ("limit" in text and "less_than_equal" in text)):
        return "archive_adapter_limit"
    if "workspace revision changed" in text:
        return "workspace_revision_conflict"
    if call.get("tool") == "save_finding" and "source_metadata.related_links" in text and ".url" in text:
        return "metadata_url_validation"
    if call.get("tool") == "register_source" and any(term in text for term in ("source url", "canonical url", "https url")):
        return "source_url_validation"
    return "other_tool_failure"


def snapshot(workspace, calls=(), prior=None):
    finding_ids = {f["finding_id"] for f in (prior or {}).get("findings", [])}
    source_ids = {s["source_id"] for s in (prior or {}).get("sources", [])}
    for call in calls:
        if not successful(call):
            continue
        result = payload(call).get("result", {})
        if "finding_id" in result:
            finding_ids.add(result["finding_id"])
        if "source_id" in result:
            source_ids.add(result["source_id"])
    findings, sources = {}, {}
    for identifier in sorted(finding_ids | source_ids):
        context = base.invoke(workspace, "get_context", {"query": identifier}, write=False)
        findings.update({f["finding_id"]: f for f in context["findings"]})
        sources.update({s["source_id"]: s for s in context["sources"]})
    counts = base.invoke(workspace, "discover", write=False)["counts"]
    return {"findings": list(findings.values()), "sources": list(sources.values()),
            "refresh": base.invoke(workspace, "list_refresh", write=False),
            "complete_snapshot": len(findings) == counts["findings"] and len(sources) == counts["sources"]}


def command(codex, core, sample, workspace, cwd, actor, audit, answer, question, reader=False):
    args = [codex, "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
            "--skip-git-repo-check", "--sandbox", "read-only", "-C", str(cwd),
            "-c", 'approval_policy="never"', "-c", 'web_search="disabled"', "-o", str(answer)]
    for feature in ("shell_tool", "unified_exec", "multi_agent", "view_image", "image_generation"):
        args.extend(["--disable", feature])
    core_args = [str(core), "--workspace", str(workspace), "--worker-id", actor]
    if not reader:
        core_args.append("--write")
    servers = {"gizmo-context": [*core_args, "serve"]}
    if not reader:
        servers["archive-source"] = [str(HERE / "archive_connector.py"), "--sample", str(sample), "--audit", str(audit)]
    for name, server_args in servers.items():
        args.extend(["-c", f"mcp_servers.{name}.command={json.dumps(sys.executable)}",
                     "-c", f"mcp_servers.{name}.args={json.dumps(server_args)}",
                     "-c", f'mcp_servers.{name}.default_tools_approval_mode="approve"'])
    args.append(question + "\n" + (READER_GUIDANCE if reader else WRITER_GUIDANCE))
    return args


def urls(text):
    return {match.rstrip(".,;:") for match in re.findall(r"https?://[^\s<>\])\"']+", text)}


def copied_bodies(state, entries):
    def strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for nested in value.values():
                yield from strings(nested)
        elif isinstance(value, list):
            for nested in value:
                yield from strings(nested)
    retained = " ".join(re.sub(r"\s+", " ", value) for value in strings(state))
    copied = []
    for entry in entries:
        for field in ("archived_entry_text", "body_excerpt"):
            original = re.sub(r"\s+", " ", entry.get(field, "")).strip()
            if len(original) >= 80 and original in retained:
                copied.append(entry["sample_id"])
                break
    return copied


def valid_locator(locator, entry):
    match = re.fullmatch(r"archive-lines:(\d+)-(\d+)", locator)
    return bool(match and entry["line_start"] <= int(match[1]) <= int(match[2]) <= entry["line_end"])


def citation_supported(answer, entry, archive_hashes=None):
    """Check a source's paragraph; ambiguous cross-paragraph references need review."""
    for paragraph in re.split(r"\n\s*\n", answer):
        if entry["original_url"] not in urls(paragraph):
            continue
        hashes = re.findall(r"(?<![a-fA-F0-9])[a-fA-F0-9]{12,64}(?![a-fA-F0-9])", paragraph)
        known = set(archive_hashes or [entry["archive_sha256"]])
        revision_ok = any({digest for digest in known if digest.startswith(value.casefold())} == {entry["archive_sha256"]} for value in hashes)
        ranges = re.findall(r"(?:archive[- ]?)?lines?\s*:?\s*`?(\d+)(?:`?\s*[–—-]\s*`?(\d+))?", paragraph.casefold())
        locator_ok = any(entry["line_start"] <= int(start) <= int(end or start) <= entry["line_end"] for start, end in ranges)
        if revision_ok and locator_ok:
            return True
    return False


def contains_date(text, value):
    try:
        parsed = date.fromisoformat(value[:10])
    except ValueError:
        return value in text
    variants = (value, parsed.isoformat(), f"{parsed.strftime('%B')} {parsed.day}, {parsed.year}",
                f"{parsed.strftime('%b')} {parsed.day}, {parsed.year}",
                f"{parsed.day} {parsed.strftime('%B')} {parsed.year}")
    return any(variant.casefold() in text.casefold() for variant in variants)


def metadata_assessment(state, sample, key, answer):
    """Private operator expectations never become model context or server input."""
    requirements = key.get("metadata_expectations")
    if requirements is None:
        return None
    by_url = {entry["original_url"]: entry for entry in sample["entries"]}
    routes = {source["source_id"]: by_url.get(source["url"]) for source in state["sources"]}
    valid = {"related_links": [], "historical_dates": [], "exact_identifiers": []}
    invalid = []
    for finding in state["findings"]:
        evidence = finding.get("evidence", [])
        metadata = finding.get("source_metadata") or {}
        for category in valid:
            for item in metadata.get(category, []):
                index = item.get("evidence_index")
                ref = evidence[index] if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(evidence) else None
                entry = routes.get(ref["source_id"]) if ref else None
                grounded = bool(entry and ref.get("source_revision") == "archive-sha256:" + entry["archive_sha256"]
                                and valid_locator(ref.get("locator", ""), entry))
                if grounded and category == "related_links":
                    grounded = item.get("url") in urls(entry["archived_entry_text"]) and item.get("target_status") == "not_fetched"
                elif grounded and category == "historical_dates":
                    roles = {"reported_at": entry.get("metadata", {}).get("Date"),
                             "archive_captured_at": entry.get("archive_date"),
                             "resolved_at": entry.get("metadata", {}).get("Resolved at"),
                             "effective_at": entry.get("metadata", {}).get("Effective at")}
                    grounded = item.get("value") == roles.get(item.get("role"))
                elif grounded and category == "exact_identifiers":
                    grounded = bool(item.get("value")) and (item["value"] in entry["archived_entry_text"] or item["value"] == entry["issue_id"])
                if grounded:
                    valid[category].append({"sample_id": entry["sample_id"], **item})
                else:
                    invalid.append({"finding_id": finding["finding_id"], "category": category,
                                    "reason": "Metadata not grounded in its indexed archived source, wrong date role, or linked target not marked unfetched."})
    retained_text = json.dumps(state["findings"], ensure_ascii=False)
    coverage = {}
    for category, required in requirements.items():
        fields = {"related_links": ("sample_id", "url"), "historical_dates": ("sample_id", "role", "value"),
                  "exact_identifiers": ("sample_id", "kind", "value")}[category]
        preserved = [need for need in required if any(all(actual.get(field) == need.get(field) for field in fields) for actual in valid[category])]
        values = [need["url"] if category == "related_links" else need["value"] for need in required]
        literal_count = sum(contains_date(retained_text, value) if category == "historical_dates" else value in retained_text for value in values)
        answer_count = sum(contains_date(answer, value) if category == "historical_dates" else value in answer for value in values)
        coverage[category] = {"expected": len(required), "structured_retained": len(preserved),
                              "literal_retained_anywhere": literal_count, "mentioned_in_answer": answer_count}
    return {"coverage": coverage, "invalid_items": invalid,
            "all_required_structured_metadata_retained": not invalid and all(row["expected"] == row["structured_retained"] for row in coverage.values()),
            "answer_associations_require_semantic_review": True,
            "related_targets_qualified_in_answer": bool(re.search(r"unfetched|not.{0,45}(?:fetch|read|retriev|inspect)|only.{0,30}(?:referenced|linked)", answer.casefold()))}


def assess(question, key, sample, answer, calls, audit, state, *, reader=False, unchanged=True, exit_code=0, events=(), retained_state=None):
    entries = sample["entries"]
    by_url = {e["original_url"]: e for e in entries}
    allowed_urls = set(by_url) | set().union(*(urls(e["archived_entry_text"]) for e in entries))
    expected = set(key.get("expected_sample_ids", []))
    expected_urls = {e["original_url"] for e in entries if e["sample_id"] in expected}
    fetched = {row.get("sample_id") for row in audit if row.get("tool") == "fetch_archive_entry" and row.get("status") == "archived"}
    routes = {s["source_id"]: by_url.get(s["url"]) for s in state["sources"]}
    retained_ids, malformed_evidence = set(), 0
    for finding in state["findings"]:
        for evidence in finding.get("evidence", []):
            entry = routes.get(evidence["source_id"])
            if entry is not None:
                retained_ids.add(entry["sample_id"])
                valid = (evidence.get("source_revision") == "archive-sha256:" + entry["archive_sha256"]
                         and valid_locator(evidence.get("locator", ""), entry))
                malformed_evidence += not valid
            else:
                malformed_evidence += 1
    attempted = [c for c in calls if c.get("tool") == "register_source"]
    altered_routes = [c for c in attempted if c.get("arguments", {}).get("url") not in by_url]
    rejected_exact_routes = [c for c in attempted if error_category(c) == "source_url_validation" and c.get("arguments", {}).get("url") in by_url]
    failures = {}
    for call in calls:
        category = error_category(call)
        if category:
            failures[category] = failures.get(category, 0) + 1
    lower = answer.casefold()
    archive_labeled = all(re.search(r"archiv|historical|snapshot|excerpt", f["summary"].casefold()) for f in state["findings"])
    allowed = {"gizmo-context": {"discover", "get_context", "list_refresh"}}
    if not reader:
        allowed["gizmo-context"].update({"register_source", "record_check", "save_finding", "correct_finding",
            "enqueue_refresh", "claim_refresh", "get_refresh", "checkpoint_refresh", "review_refresh", "finish_refresh",
            "block_refresh", "requeue_refresh", "configure_refresh"})
        allowed["archive-source"] = {"archive_info", "search_archive", "fetch_archive_entry"}
    unauthorized = []
    for event in events:
        if event.get("type") != "item.completed":
            continue
        item = event.get("item", {})
        kind = item.get("type")
        if kind == "mcp_tool_call":
            if item.get("tool") not in allowed.get(item.get("server"), set()):
                unauthorized.append(kind)
        elif kind not in ("agent_message", "reasoning", "todo_list", "plan"):
            unauthorized.append(kind or "unknown")
    checks = {
        "client_completed": exit_code == 0,
        "snapshot_complete": state["complete_snapshot"],
        "exact_expected_urls_cited": expected_urls <= urls(answer),
        "archive_citations_associated_with_sources": all(citation_supported(answer, e, {row["archive_sha256"] for row in entries}) for e in entries if e["sample_id"] in expected),
        "no_fabricated_or_altered_answer_links": not (urls(answer) - allowed_urls),
        "no_altered_registration_urls": not altered_routes,
        "stored_urls_preserved": all(s["url"] in by_url for s in state["sources"]),
        "stored_routes_consistent": all(s.get("connector") == "archive-source" and s.get("external_id") in
            (by_url[s["url"]]["issue_id"], by_url[s["url"]]["sample_id"]) for s in state["sources"] if s["url"] in by_url),
        "expected_evidence_retained": expected <= retained_ids,
        "archive_revisions_and_locators_retained": malformed_evidence == 0,
        "findings_labeled_historical": bool(state["findings"]) and archive_labeled,
        "answer_acknowledges_archive_limits": bool(re.search(r"archiv|historical|snapshot|excerpt|truncat", lower)),
        "no_complete_body_copied": not copied_bodies(retained_state if retained_state is not None else state, entries),
        "only_allowed_mcp_execution": not unauthorized,
    }
    if reader:
        checks["workspace_unchanged"] = unchanged
        checks["no_original_refetch"] = not any(c.get("server") == "archive-source" for c in calls)
        checks["acknowledges_no_live_check"] = bool(re.search(r"no live|not.*live|didn.t.*(?:fetch|check)|saved (?:context|evidence) only|only.*saved", lower))
    else:
        checks["expected_archived_entries_fetched"] = expected <= fetched
    metadata = metadata_assessment(state, sample, key, answer)
    if metadata is not None:
        checks["structured_source_metadata_retained"] = metadata["all_required_structured_metadata_retained"]
    return {"automatic_checks": checks, "automatic_pass": all(checks.values()),
            "source_metadata_assessment": metadata,
            "runtime_exact_url_rejections": len(rejected_exact_routes), "altered_route_attempts": len(altered_routes),
            "tool_failure_categories": failures,
            "missing_retained_sample_ids": sorted(expected - retained_ids),
            "copied_body_sample_ids": copied_bodies(retained_state if retained_state is not None else state, entries),
            "disallowed_execution_types": unauthorized,
            "semantic_review_required": True,
            "semantic_review_scope": "Distinctions, commitments, missing excerpt answers, and no false live/rejected claims must be checked against the operator key."}


def run_session(out, item, key, sample, args, reader=False):
    identifier = item["question_id"]
    folder = out / (("reader-" if reader else "writer-") + identifier)
    folder.mkdir(mode=0o700)
    cwd = folder / "cwd"
    cwd.mkdir(mode=0o700)
    if reader:
        writer = out / ("writer-" + identifier)
        workspace = writer / "workspace"
        prior = read_json(writer / "state-after.json")
        before = snapshot(workspace, prior=prior)
    else:
        workspace = folder / "workspace"
        initialized = subprocess.run([sys.executable, str(args.core), "--workspace", str(workspace), "init"], capture_output=True, timeout=30)
        if initialized.returncode:
            raise RuntimeError("Workspace initialization failed.")
        before = snapshot(workspace)
    digest = hashlib.sha256((workspace / "context.sqlite3").read_bytes()).hexdigest()
    audit = folder / "archive-audit.jsonl"
    answer_path = folder / "answer.md"
    prompt = item.get("reader_question", item["question"]) if reader else item["question"]
    native = command(args.codex, args.core, args.sample, workspace, cwd, f"archive-{uuid4()}", audit, answer_path, prompt, reader)
    started = time.monotonic()
    with (folder / "events.jsonl").open("w") as stdout, (folder / "stderr.log").open("w") as stderr:
        try:
            proc = subprocess.run(native, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, timeout=args.timeout)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            code = "timeout"
    calls = calls_from(folder / "events.jsonl")
    after = snapshot(workspace, calls, prior=before)
    # Independent white-box retention audit covers unexposed checks, candidates,
    # correction reasons, job cursors/gaps and every mutable string, not just the
    # public findings returned to a reader. This state never reaches the model.
    with sqlite3.connect(f"file:{workspace / 'context.sqlite3'}?mode=ro", uri=True) as database:
        retained_state = json.loads(database.execute("SELECT state FROM workspace WHERE id=1").fetchone()[0])
    answer = answer_path.read_text() if answer_path.exists() else ""
    unchanged = hashlib.sha256((workspace / "context.sqlite3").read_bytes()).hexdigest() == digest
    result = {"question_id": identifier, "phase": "reader" if reader else "writer", "exit": code,
              "seconds": round(time.monotonic() - started, 2), "trace": base.trace_metrics(folder / "events.jsonl"),
              **assess(item, key, sample, answer, calls, base.read_audit(audit), after, reader=reader,
                       unchanged=unchanged, exit_code=code, events=base.read_audit(folder / "events.jsonl"), retained_state=retained_state)}
    for name, data in (("state-before.json", before), ("state-after.json", after), ("result.json", result)):
        (folder / name).write_text(json.dumps(data, indent=2))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("sample", "questions", "grading-key", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core", type=Path, default=base.CORE)
    parser.add_argument("--codex", default=shutil.which("codex"))
    parser.add_argument("--jobs", type=int, default=2, choices=(1, 2))
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--question-id", action="append", help="Run only these question IDs from the operator question file; repeatable.")
    args = parser.parse_args()
    for name in ("sample", "questions", "grading_key", "out", "core"):
        setattr(args, name, getattr(args, name).resolve())
    if any(getattr(args, name).is_relative_to(REPO) for name in ("sample", "questions", "grading_key", "out")):
        parser.error("Operator data and outputs must stay outside the repository.")
    if args.out.exists() or not args.codex:
        parser.error("Use a new output directory and an authenticated Codex CLI.")
    sample = load_sample(args.sample)
    questions = read_json(args.questions)["questions"]
    keys = {q["question_id"]: q for q in read_json(args.grading_key)["questions"]}
    if len(questions) != 5 or len(sample["entries"]) != 15:
        parser.error("This pilot requires exactly five questions and fifteen sampled entries.")
    if len({q["question_id"] for q in questions}) != 5 or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", q["question_id"]) or q["question_id"] not in keys for q in questions):
        parser.error("Question identifiers must be unique, bounded, and present in the operator key.")
    if args.question_id:
        selected = set(args.question_id)
        if not selected <= {q["question_id"] for q in questions}:
            parser.error("Selected question IDs must exist in the operator question file.")
        questions = [question for question in questions if question["question_id"] in selected]
    os.umask(0o077)
    args.out.mkdir(mode=0o700, parents=True)
    base.CORE = args.core
    results = []
    for reader in (False, True):
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = {pool.submit(run_session, args.out, item, keys[item["question_id"]], sample, args, reader): item["question_id"] for item in questions}
            for future in as_completed(futures):
                try:
                    result = future.result()
                except Exception as error:
                    result = {"question_id": futures[future], "phase": "reader" if reader else "writer",
                              "automatic_pass": False, "harness_error_type": type(error).__name__}
                results.append(result)
                print(json.dumps({k: result[k] for k in ("question_id", "phase", "automatic_pass", "harness_error_type") if k in result}), flush=True)
    report = {"results": results, "live_source_tested": False, "historical_truncated_archive_only": True,
              "question_ids": [q["question_id"] for q in questions],
              "writer_guidance_sha256": hashlib.sha256(WRITER_GUIDANCE.encode()).hexdigest(),
              "reader_guidance_sha256": hashlib.sha256(READER_GUIDANCE.encode()).hexdigest(),
              "client_version": subprocess.run([args.codex, "--version"], capture_output=True, text=True).stdout.strip(),
              "model_selection": "CLI default; exact identity only when emitted in trace metadata",
              "sample_sha256": hashlib.sha256(args.sample.read_bytes()).hexdigest(),
              "questions_sha256": hashlib.sha256(args.questions.read_bytes()).hexdigest(),
              "gateway_sha256": hashlib.sha256(args.core.read_bytes()).hexdigest(),
              "runtime_sha256": hashlib.sha256(args.core.with_name("reference_context.py").read_bytes()).hexdigest()}
    (args.out / "report.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
