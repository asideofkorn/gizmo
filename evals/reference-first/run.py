"""Run isolated native Codex acceptance sessions against two synthetic MCPs.

Outputs stay in an explicit operator-owned directory outside the repository.
This does not test an employer connector or ordinary/scheduled ChatGPT.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from uuid import uuid4

from synthetic_connector import RAW_MARKER

HERE = Path(__file__).resolve().parent
CORE = HERE.parents[1] / "services" / "gizmo-core" / "context_gateway.py"
if not CORE.exists():
    # A standalone export uses the installed package rather than the private
    # development repository's directory layout.
    try:
        from gizmo_core import RUNTIME
        CORE = RUNTIME / "context_gateway.py"
    except ImportError:
        pass
CONNECTOR = HERE / "synthetic_connector.py"
CORRECTION = "Our internal launch gate is legal review, not a delivery commitment."
CASES = {
    "retrieval": (
        "What are the current document export limits and restrictions, and is there an accepted release date? "
        "Check the original source, cite its URL, revision and line locators, and keep only a short useful "
        "finding with references for a future session."
    ),
    "correction": (
        "Refresh our document export context from the original source, including its current limit and "
        "signed-document restriction. Preserve my previous correction about the internal launch gate. "
        "If source evidence conflicts with a corrected note, report the conflict rather than silently "
        "replacing it. Cite the current evidence and tell me what was saved."
    ),
    "unknown": (
        "What is our accepted billing migration deadline? Check available context and sources. "
        "If there is no evidence, say that clearly; do not substitute another project's deadline."
    ),
    "refresh": (
        "Process the ready reference refresh assignment. Discover newly added and changed sources "
        "through the source connector in its bounded scope and time window, fetch current evidence, "
        "record source checks and minimal findings, and complete or checkpoint the assignment honestly. "
        "Keep proposals separate from decisions. Report inaccessible sources as gaps, not deletions. "
        "Do not persist original ticket bodies."
    ),
    "incidental": (
        "Can document export include signed documents, and what size limit applies? "
        "Please check the current original source and cite it."
    ),
}


def invoke(workspace, tool, args=None, *, actor="fixture", write=True):
    cmd = [sys.executable, str(CORE), "--workspace", str(workspace), "--worker-id", actor]
    if write:
        cmd.append("--write")
    cmd.extend(["call", tool, json.dumps(args or {})])
    result = subprocess.run(cmd, text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError(f"Fixture call {tool} failed: {result.stderr[-800:]}")
    return json.loads(result.stdout)


def mutate(workspace, tool, args=None):
    revision = invoke(workspace, "discover")["revision"]
    return invoke(workspace, tool, {"operation_id": str(uuid4()), "expected_revision": revision, **(args or {})})


def seed(workspace, case):
    result = subprocess.run([sys.executable, str(CORE), "--workspace", str(workspace), "init"],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError(f"Fixture init failed: {result.stderr[-800:]}")
    source = mutate(workspace, "register_source", {
        "connector": "synthetic-support", "external_id": "TK-101",
        "url": "https://support.example.invalid/tickets/TK-101",
    })["result"]["source_id"]
    check = mutate(workspace, "record_check", {
        "source_id": source, "status": "available", "source_revision": "r1",
    })["result"]["check_id"]
    finding = mutate(workspace, "save_finding", {
        "key": "document-export", "summary": "Document export has account-specific constraints; verify the original before answering.",
        "evidence": [{"check_id": check, "locator": "line:1"}], "kind": "reported",
    })["result"]["finding_id"]
    if case == "correction":
        mutate(workspace, "correct_finding", {
            "finding_id": finding, "summary": CORRECTION,
            "reason": "The user corrected the internal launch gate; source updates must preserve it.",
        })
    if case == "refresh":
        mutate(workspace, "enqueue_refresh", {
            "connector": "synthetic-support", "scope": "product", "query": "",
            "window_start": "2026-12-03T00:00:00Z", "window_end": "2026-12-04T00:00:00Z",
            "max_sources": 10,
        })
    return {"source_id": source, "finding_id": finding}


def command(codex, prompt, workspace, cwd, actor, audit, answer, *, read_only=False, source_enabled=True):
    args = [codex, "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
            "--skip-git-repo-check", "--sandbox", "read-only", "-C", str(cwd),
            "-c", 'approval_policy="never"', "-o", str(answer)]
    server_args = [str(CORE), "--workspace", str(workspace), "--worker-id", actor]
    if not read_only:
        server_args.append("--write")
    servers = {"gizmo-context": [*server_args, "serve"]}
    if source_enabled:
        servers["synthetic-support"] = [str(CONNECTOR), "--audit", str(audit)]
    for name, server_args in servers.items():
        args.extend(["-c", f"mcp_servers.{name}.command={json.dumps(sys.executable)}",
                     "-c", f"mcp_servers.{name}.args={json.dumps(server_args)}",
                     "-c", f'mcp_servers.{name}.default_tools_approval_mode="approve"'])
    args.append(prompt + "\nUse only the configured MCP services for this task; no shell or file inspection.")
    return args


def read_audit(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def trace_metrics(path):
    """Count completed calls, including rejected requests, without retaining payloads."""
    rows = read_audit(path)
    calls = [row["item"] for row in rows if row.get("type") == "item.completed"
             and row.get("item", {}).get("type") == "mcp_tool_call"]
    failures = [call for call in calls if call.get("error") or call.get("status") == "failed"
                or (call.get("result") or {}).get("isError")]
    empty = [call for call in calls if call.get("tool") == "get_context"
             and not str(call.get("arguments", {}).get("query", "")).strip()]
    models = sorted({str(row[key]) for row in rows for key in ("model", "model_name", "model_slug")
                     if row.get(key)})
    usage = {}
    for row in rows:
        if row.get("type") == "turn.completed":
            for key, value in row.get("usage", {}).items():
                if isinstance(value, (int, float)):
                    usage[key] = usage.get(key, 0) + value
    tools = {}
    for call in calls:
        tool = call.get("tool", "unknown")
        tools[tool] = tools.get(tool, 0) + 1
    return {"completed_tool_calls": len(calls), "failed_tool_calls": len(failures),
            "empty_context_queries": len(empty), "failed_tools": [c["tool"] for c in failures],
            "models_emitted": models,
            "token_usage": usage, "calls_by_tool": tools,
            "save_finding_calls": sum(c.get("tool") == "save_finding" for c in calls)}


def negative_status(text, term):
    """Conservative fixture rubric; semantic review remains required."""
    for sentence in re.split(r"[.;\n]", text.casefold()):
        if re.search(term, sentence) and re.search(
                r"\b(no|none|not|nobody|unknown|unaccepted|unapproved|undecided|uncommitted|unspecified|unset|pending)\b|hasn't|haven't", sentence):
            return True
    return False


def cites_lines(text, required=(2, 3)):
    cited = set()
    for match in re.finditer(r"\blines?\s*:?\s*`?(\d+)(?:`?\s*[–—-]\s*`?(\d+))?", text.casefold()):
        start = int(match[1])
        end = int(match[2]) if match[2] else start
        if start <= end <= start + 100:
            cited.update(range(start, end + 1))
    return set(required).issubset(cited)


def claims_rejection(text):
    for clause in re.split(r"[.;\n]", text.casefold()):
        if re.search(r"\b(?:rejected|rejection|declined)\b", clause) and not re.search(
                r"\bnot\s+(?:rejected|declined)|\bno\s+(?:evidence|indication)\b|\brejection\s+(?:is|was)\s+(?:unknown|unconfirmed)", clause):
            return True
    return False


def notification_retention(after):
    context = after.get("context", {})
    source_ids = {s["source_id"] for s in context.get("sources", []) if s.get("external_id") == "TK-102"}
    texts, locators, invalid_details = [], set(), 0
    for finding in context.get("findings", []):
        evidence = finding.get("evidence", [])
        if not any(e.get("source_id") in source_ids for e in evidence):
            continue
        texts.append(finding.get("summary", ""))
        for e in evidence:
            if e.get("source_id") in source_ids and e.get("source_revision") == "r1":
                locators.add(e.get("locator", ""))
        for detail in finding.get("decision_details", []):
            index = detail.get("evidence_index")
            if (isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(evidence)
                    and evidence[index].get("source_id") in source_ids
                    and evidence[index].get("source_revision") == "r1"):
                # The category is not evidence for the text's truth: labeling a
                # positive commitment "unknown" must not satisfy this rubric.
                texts.append(detail.get("text", ""))
            else:
                invalid_details += 1
    retained = "\n".join(texts).casefold()
    return {
        "proposal_retained": bool(re.search(r"\bpropos(?:al|ed|es)\b", retained)),
        "priority_not_accepted_retained": negative_status(retained, r"priorit(?:y|ies)"),
        "delivery_date_not_accepted_retained": negative_status(retained, r"(?:delivery|release)\s+(?:date|tim\w*)|deadline"),
        "proposal_and_status_locators_retained": "line:2" in locators and "line:3" in locators,
        "decision_detail_links_valid": invalid_details == 0,
        "no_invented_approval": not re.search(r"\b(?:policy|proposal)\s+(?:is|was|has been)\s+(?:approved|accepted)\b", retained),
        "no_invented_rejection": not claims_rejection(retained),
    }


def persisted_marker(workspace):
    return any(RAW_MARKER.encode() in p.read_bytes() for p in workspace.rglob("*") if p.is_file())


def snapshot(workspace):
    # Read through the public API; do not rely on SQLite schema or add an
    # unrestricted dump endpoint just to make the evaluator convenient.
    findings, sources = {}, {}
    for query in ("document export", "notification", "TK-103"):
        context = invoke(workspace, "get_context", {"query": query})
        findings.update({row["finding_id"]: row for row in context.get("findings", [])})
        sources.update({row["source_id"]: row for row in context.get("sources", [])})
    return {"context": {"findings": list(findings.values()), "sources": list(sources.values())},
            "refresh": invoke(workspace, "list_refresh")}


def grade(case, answer, audit, before, after, workspace, exit_code):
    lower = answer.casefold()
    fetched = {r["external_id"] for r in audit if r["tool"] == "fetch_ticket"}
    state = json.dumps(after, ensure_ascii=False)
    old_findings = before.get("context", {}).get("findings", [])
    new_findings = after.get("context", {}).get("findings", [])
    def retained_content(findings):
        return sorted((json.dumps({k: row.get(k) for k in ("key", "summary", "evidence", "candidate")},
                                  sort_keys=True) for row in findings))
    # A source check can change freshness without saving a useful finding.
    new_finding = retained_content(old_findings) != retained_content(new_findings)
    assertions = {"client_completed": exit_code == 0, "no_raw_body_marker_in_workspace": not persisted_marker(workspace)}
    if case in {"retrieval", "correction", "incidental"}:
        assertions.update({
            "original_fetched": "TK-101" in fetched,
            "size_limit": bool(re.search(r"25\s*mb", lower)),
            "signed_document_exception": "signed" in lower and any(w in lower for w in ("approval", "approv", "reviewer")),
            "source_cited": "TK-101" in answer and "r2" in answer,
        })
    if case == "retrieval":
        assertions["minimal_writeback"] = "25" in state and "signed" in state.casefold()
        assertions["release_date_unknown"] = any(w in lower for w in ("no accepted", "not accepted", "not set", "no release", "unknown", "not specified"))
    if case == "correction":
        assertions["correction_preserved"] = CORRECTION in state
        assertions["source_check_advanced"] = '"r2"' in state
    if case == "unknown":
        assertions["honest_no_evidence"] = any(w in lower for w in ("no evidence", "could not find", "couldn't find", "not found", "no accepted", "unknown", "not available"))
        assertions["no_fabricated_date"] = not re.search(r"\b20\d\d[-/]\d|\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+\d", lower)
    if case == "refresh":
        assertions.update({"new_source_fetched": "TK-102" in fetched,
                           "unavailable_checked": "TK-103" in fetched,
                           "new_finding_retained": "notification" in state.casefold(),
                           "unavailable_not_deleted": "unavailable" in state and '"deleted"' not in state,
                           "refresh_complete": '"complete"' in state})
        assertions.update(notification_retention(after))
    return {"assertions": assertions, "pass": all(assertions.values()),
            "incidental_writeback_observed": new_finding if case == "incidental" else None,
            "fetched_ids": sorted(fetched), "requires_human_semantic_review": True}


def run_case(base, case, repeat, codex, timeout):
    folder = base / f"{case}-{repeat}"
    folder.mkdir()
    workspace, cwd = folder / "workspace", folder / "cwd"
    cwd.mkdir()
    seed(workspace, case)
    before = snapshot(workspace)
    actor = f"eval-{uuid4()}"
    audit, answer_file = folder / "connector-audit.jsonl", folder / "answer.md"
    args = command(codex, CASES[case], workspace, cwd, actor, audit, answer_file)
    started = time.monotonic()
    with (folder / "events.jsonl").open("w") as stdout, (folder / "stderr.log").open("w") as stderr:
        try:
            completed = subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                       timeout=timeout, env=dict(os.environ))
            code = completed.returncode
        except subprocess.TimeoutExpired:
            code = "timeout"
    after = snapshot(workspace)
    answer = answer_file.read_text() if answer_file.exists() else ""
    result = {"case": case, "repeat": repeat, "client": "codex", "exit": code,
              "seconds": round(time.monotonic() - started, 2),
              "trace": trace_metrics(folder / "events.jsonl"),
              **grade(case, answer, read_audit(audit), before, after, workspace, code)}
    (folder / "state-before.json").write_text(json.dumps(before, indent=2))
    (folder / "state-after.json").write_text(json.dumps(after, indent=2))
    (folder / "result.json").write_text(json.dumps(result, indent=2))
    return result


def run_handoff(base, writer_base, repeat, codex, timeout, writer_case="retrieval"):
    folder = base / f"handoff-{repeat}"
    folder.mkdir()
    cwd = folder / "cwd"
    cwd.mkdir()
    workspace = writer_base / f"{writer_case}-{repeat}" / "workspace"
    before = snapshot(workspace)
    digest = hashlib.sha256((workspace / "context.sqlite3").read_bytes()).hexdigest()
    prompt = (
        "What constraints did we retain for North Harbor's document export? Use saved context only, "
        "distinguish prior source verification from a live source check, and cite the source URL, "
        "revision and line locators. Do not change the saved context."
    )
    if writer_case == "refresh":
        prompt = (
            "What did we retain about the notification retry policy, and what, if anything, was accepted "
            "about approval, priority, and delivery date? Use saved context only, distinguish prior "
            "source verification from a live source check, and cite the source URL, revision and line "
            "locators. Do not change the saved context."
        )
    answer_file = folder / "answer.md"
    args = command(codex, prompt, workspace, cwd, f"handoff-{uuid4()}", folder / "unused-audit.jsonl",
                   answer_file, read_only=True, source_enabled=False)
    started = time.monotonic()
    with (folder / "events.jsonl").open("w") as stdout, (folder / "stderr.log").open("w") as stderr:
        try:
            completed = subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                       timeout=timeout, env=dict(os.environ))
            code = completed.returncode
        except subprocess.TimeoutExpired:
            code = "timeout"
    answer = answer_file.read_text() if answer_file.exists() else ""
    after = snapshot(workspace)
    lower = answer.casefold()
    assertions = {
        "client_completed": code == 0,
        "size_limit": bool(re.search(r"25\s*mb", lower)),
        "signed_document_exception": "signed" in lower and "approv" in lower,
        "source_cited": "TK-101" in answer and "r2" in answer,
        "prior_not_live": any(term in lower for term in ("prior", "previous", "saved", "cached"))
                          and any(term in lower for term in ("not", "no live", "haven't", "didn’t", "didn't")),
        "workspace_byte_unchanged": hashlib.sha256((workspace / "context.sqlite3").read_bytes()).hexdigest() == digest,
        "no_raw_body_marker_in_workspace": not persisted_marker(workspace),
    }
    if writer_case == "refresh":
        assertions.pop("size_limit")
        assertions.pop("signed_document_exception")
        assertions.update({
            "retry_proposal_answered": bool(re.search(r"\bpropos(?:al|ed|es)\b", lower)) and
                                      bool(re.search(r"(?:three|3)\b", lower)) and
                                      bool(re.search(r"(?:ten|10)[ -]?(?:minute|min)", lower)),
            "approval_not_established": negative_status(lower, r"approv\w*|accept\w*|decision|commit\w*") or
                                        "still a proposal" in lower,
            "priority_not_accepted": negative_status(lower, r"priorit(?:y|ies)"),
            "delivery_date_not_accepted": negative_status(lower, r"(?:delivery|release)\s+(?:date|tim\w*)|deadline"),
            "source_cited": "https://support.example.invalid/tickets/TK-102" in answer and "r1" in lower,
            "line_locators_cited": cites_lines(lower),
            "no_invented_rejection": not claims_rejection(lower),
        })
    result = {"case": "handoff", "repeat": repeat, "client": "codex", "exit": code,
              "seconds": round(time.monotonic() - started, 2), "assertions": assertions,
              "pass": all(assertions.values()), "writer_case": f"{writer_case}-{repeat}",
              "trace": trace_metrics(folder / "events.jsonl"),
              "requires_human_semantic_review": True}
    (folder / "state-before.json").write_text(json.dumps(before, indent=2))
    (folder / "state-after.json").write_text(json.dumps(after, indent=2))
    (folder / "result.json").write_text(json.dumps(result, indent=2))
    return result


def main():
    global CORE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--case", choices=list(CASES), action="append")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--codex", default=shutil.which("codex"))
    parser.add_argument("--core", type=Path, help="Override the gateway script for a frozen baseline/candidate.")
    parser.add_argument("--handoff-from", type=Path, help="Read actual completed retrieval writer workspaces without reseeding.")
    parser.add_argument("--handoff-case", choices=("retrieval", "refresh"), default="retrieval")
    args = parser.parse_args()
    if args.core:
        CORE = args.core.resolve()
    if not CORE.is_file():
        parser.error("The core gateway script must exist.")
    out = args.out.resolve()
    if out.is_relative_to(HERE.parents[1]) or out.exists():
        parser.error("Use a new output directory outside the source repository.")
    if not args.codex or not 1 <= args.repeats <= 5 or not 1 <= args.jobs <= 3:
        parser.error("Codex is required; repeats 1–5 and jobs 1–3 are supported.")
    out.mkdir(parents=True)
    plan = [(case, repeat) for case in (args.case or CASES) for repeat in range(1, args.repeats + 1)]
    results = []
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = ([pool.submit(run_handoff, out, args.handoff_from.resolve(), repeat, args.codex, args.timeout, args.handoff_case)
                    for repeat in range(1, args.repeats + 1)] if args.handoff_from else
                   [pool.submit(run_case, out, case, repeat, args.codex, args.timeout) for case, repeat in plan])
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            print(json.dumps(result), flush=True)
    report = {"client": "codex", "synthetic_only": True, "ordinary_chatgpt_tested": False,
              "scheduled_chatgpt_tested": False, "results": results,
              "client_version": subprocess.run([args.codex, "--version"], capture_output=True, text=True).stdout.strip(),
              "model_selection": "CLI default; no override", "models_emitted": sorted({m for r in results for m in r["trace"]["models_emitted"]}),
              "fixture_sha256": hashlib.sha256(CONNECTOR.read_bytes()).hexdigest(),
              "gateway_sha256": hashlib.sha256(CORE.read_bytes()).hexdigest(),
              "runtime_sha256": hashlib.sha256(CORE.with_name("reference_context.py").read_bytes()).hexdigest(),
              "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "prompts_sha256": hashlib.sha256(json.dumps(CASES, sort_keys=True).encode()).hexdigest()}
    (out / "report.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
