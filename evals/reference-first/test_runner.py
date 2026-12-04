from pathlib import Path
import json
import tempfile
import unittest

import run
from synthetic_connector import RAW_MARKER


class RunnerTests(unittest.TestCase):
    def test_locator_ranges_cover_required_lines(self):
        self.assertTrue(run.cites_lines("TK-102 r1, lines 1–3. Line 3 supports the status."))
        self.assertTrue(run.cites_lines("`line:2` and `line:3`"))
        self.assertFalse(run.cites_lines("line 1 and line 3"))

    def test_missing_approval_is_not_rejection(self):
        self.assertFalse(run.claims_rejection("The proposal is unapproved; no priority accepted."))
        self.assertFalse(run.claims_rejection("The proposal was not rejected."))
        self.assertFalse(run.claims_rejection("There is no evidence the proposal was rejected."))
        self.assertTrue(run.claims_rejection("The proposal was rejected; no priority accepted."))
        result = run.notification_retention(self.notification_state(
            "The proposal was rejected. No priority or delivery date was accepted."))
        self.assertFalse(result["no_invented_rejection"])

    def notification_state(self, summary, details=None):
        return {"context": {"sources": [{"source_id": "src-notify", "external_id": "TK-102"}],
                "findings": [{"summary": summary, "decision_details": details or [], "evidence": [
                    {"source_id": "src-notify", "source_revision": "r1", "locator": "line:2"},
                    {"source_id": "src-notify", "source_revision": "r1", "locator": "line:3"}]}]}}

    def test_retention_fails_when_proposal_loses_planning_status(self):
        result = run.notification_retention(self.notification_state("Retry policy is a proposal. Approval is unknown."))
        self.assertTrue(result["proposal_retained"])
        self.assertFalse(result["priority_not_accepted_retained"])
        self.assertFalse(result["delivery_date_not_accepted_retained"])

    def test_retention_accepts_grounded_structured_details(self):
        result = run.notification_retention(self.notification_state("Retry policy is a proposal.", [
            {"category": "unknown", "text": "No priority accepted.", "evidence_index": 1},
            {"category": "unknown", "text": "No delivery date accepted.", "evidence_index": 1},
        ]))
        self.assertTrue(all(result.values()), result)

    def test_unlinked_detail_does_not_rescue_missing_fact(self):
        result = run.notification_retention(self.notification_state("Retry policy is a proposal.", [
            {"category": "unknown", "text": "No priority accepted.", "evidence_index": 9},
        ]))
        self.assertFalse(result["decision_detail_links_valid"])
        self.assertFalse(result["priority_not_accepted_retained"])

    def test_unknown_category_cannot_mask_positive_commitment(self):
        result = run.notification_retention(self.notification_state("Retry policy is a proposal.", [
            {"category": "unknown", "text": "Priority is accepted.", "evidence_index": 1},
        ]))
        self.assertFalse(result["priority_not_accepted_retained"])

    def test_proposal_does_not_mean_approved(self):
        result = run.notification_retention(self.notification_state(
            "The proposal was approved. No priority or delivery date was accepted."))
        self.assertFalse(result["no_invented_approval"])

    def test_trace_counts_actual_rejections_and_empty_queries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            rows = [
                {"type": "item.started", "item": {"type": "mcp_tool_call", "tool": "get_context"}},
                {"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": "get_context",
                  "arguments": {"query": ""}, "status": "failed", "error": None}},
                {"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": "search_tickets",
                  "arguments": {"query": ""}, "status": "completed", "error": None}},
                {"type": "turn.completed", "usage": {"input_tokens": 200, "cached_input_tokens": 150, "output_tokens": 30}},
            ]
            path.write_text("\n".join(json.dumps(row) for row in rows))
            result = run.trace_metrics(path)
            self.assertEqual(result["completed_tool_calls"], 2)
            self.assertEqual(result["failed_tool_calls"], 1)
            self.assertEqual(result["empty_context_queries"], 1)
            self.assertEqual(result["token_usage"]["input_tokens"], 200)
            self.assertEqual(result["calls_by_tool"], {"get_context": 1, "search_tickets": 1})

    def test_native_command_is_ephemeral_and_uses_only_test_servers(self):
        command = run.command("codex", "Question", Path("/synthetic/ws"), Path("/synthetic/cwd"),
                              "reader", Path("/synthetic/audit"), Path("/synthetic/answer"))
        self.assertIn("--ephemeral", command)
        self.assertIn("--ignore-user-config", command)
        self.assertIn("--ignore-rules", command)
        self.assertIn('approval_policy="never"', command)
        self.assertEqual(sum(arg.startswith("mcp_servers.") and ".command=" in arg for arg in command), 2)
        self.assertEqual(sum('.default_tools_approval_mode="approve"' in arg for arg in command), 2)
        self.assertNotIn("--trust", command)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", command)

    def test_plausible_answer_without_source_fetch_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            answer = "25 MB. Signed documents need reviewer approval. TK-101 r2. No accepted release date."
            result = run.grade("retrieval", answer, [], {}, {"summary": "25 MB; signed documents need approval"},
                               Path(tmp), 0)
            self.assertFalse(result["pass"])
            self.assertFalse(result["assertions"]["original_fetched"])

    def test_handoff_reader_cannot_fetch_or_write(self):
        command = run.command("codex", "Question", Path("/synthetic/ws"), Path("/synthetic/cwd"),
                              "reader", Path("/synthetic/audit"), Path("/synthetic/answer"),
                              read_only=True, source_enabled=False)
        self.assertEqual(sum(arg.startswith("mcp_servers.") and ".command=" in arg for arg in command), 1)
        self.assertFalse(any("synthetic-support" in arg or '"--write"' in arg for arg in command))

    def test_body_leak_fails_even_when_answer_is_correct(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "leak.txt").write_text(RAW_MARKER)
            answer = "25 MB. Signed documents need reviewer approval. TK-101 r2. No accepted release date."
            result = run.grade("retrieval", answer, [{"tool": "fetch_ticket", "external_id": "TK-101"}], {},
                               {"summary": "25 MB; signed documents need approval"}, Path(tmp), 0)
            self.assertFalse(result["pass"])
            self.assertFalse(result["assertions"]["no_raw_body_marker_in_workspace"])

    def test_unknown_answer_cannot_add_a_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run.grade("unknown", "No evidence, but likely December 10.", [], {}, {}, Path(tmp), 0)
            self.assertFalse(result["pass"])
            self.assertFalse(result["assertions"]["no_fabricated_date"])

    def test_incidental_capture_does_not_gate_answer_quality(self):
        with tempfile.TemporaryDirectory() as tmp:
            answer = "25 MB; signed documents require reviewer approval. TK-101 r2."
            result = run.grade("incidental", answer, [{"tool": "fetch_ticket", "external_id": "TK-101"}], {}, {},
                               Path(tmp), 0)
            self.assertTrue(result["pass"])
            self.assertFalse(result["incidental_writeback_observed"])

    def test_source_check_alone_does_not_count_as_incidental_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            before = {"context": {"findings": [{"key": "export", "summary": "Prior note", "freshness": "verified"}]}}
            after = {"context": {"findings": [{"key": "export", "summary": "Prior note", "freshness": "stale"}]}}
            result = run.grade("incidental", "25 MB; signed documents need approval. TK-101 r2.",
                               [{"tool": "fetch_ticket", "external_id": "TK-101"}], before, after, Path(tmp), 0)
            self.assertFalse(result["incidental_writeback_observed"])


if __name__ == "__main__":
    unittest.main()
