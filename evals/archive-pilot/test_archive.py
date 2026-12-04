"""Fictional fixtures only. No operator sample, key, URLs or questions are embedded."""
import hashlib
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import archive_connector

spec = importlib.util.spec_from_file_location("archive_pilot_runner", HERE / "run.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def fixture():
    body = "Fictional long archive excerpt: a customer asked about a blue widget, but the clipped record supplies no accepted launch date."
    text = "Issue fixture-1\nTitle: Blue widget question\n" + body + "\n"
    entry = {"sample_id": "fixture-1", "issue_id": "issue-fixture-1", "title": "Blue widget question",
             "original_url": "https://support.example.invalid/issues?issueNumber=123",
             "source_file": "/operator/private/archive.md", "line_start": 20, "line_end": 30,
             "archive_sha256": "a" * 64, "entry_sha256": hashlib.sha256(text.encode()).hexdigest(),
             "archived_entry_text": text, "body_excerpt": body, "truncated": True,
             "body_cap_chars": 400, "body_cap_reached": False, "archive_month": "2001-01"}
    return {"schema_version": 1, "source_kind": "fictional_archive", "snapshot_note": "Historical test excerpt.", "entries": [entry]}


def state(sample):
    entry = sample["entries"][0]
    return {"complete_snapshot": True,
            "sources": [{"source_id": "source-1", "url": entry["original_url"], "connector": "archive-source", "external_id": entry["issue_id"]}],
            "findings": [{"finding_id": "finding-1", "summary": "Historical archive: widget launch timing is unknown.",
                          "evidence": [{"source_id": "source-1", "source_revision": "archive-sha256:" + entry["archive_sha256"], "locator": "archive-lines:22-25"}]}]}


class ArchiveTests(unittest.TestCase):
    def metadata_fixture(self):
        sample = fixture()
        entry = sample["entries"][0]
        entry["metadata"] = {"Date": "2001-01-02"}
        entry["archive_date"] = "2001-02-03"
        link = "https://engineering.example.invalid/issue/EX-7"
        entry["archived_entry_text"] += f"\nLinked: {link}\nEvent: widget.delivery.ready\n"
        retained = state(sample)
        retained["findings"][0]["source_metadata"] = {
            "related_links": [{"url": link, "target_status": "not_fetched", "evidence_index": 0}],
            "historical_dates": [{"role": "reported_at", "value": "2001-01-02", "evidence_index": 0},
                                 {"role": "archive_captured_at", "value": "2001-02-03", "evidence_index": 0}],
            "exact_identifiers": [{"kind": "event_name", "value": "widget.delivery.ready", "evidence_index": 0}],
        }
        requirements = {"related_links": [{"sample_id": "fixture-1", "url": link}],
                        "historical_dates": [{"sample_id": "fixture-1", "role": "reported_at", "value": "2001-01-02"},
                                             {"sample_id": "fixture-1", "role": "archive_captured_at", "value": "2001-02-03"}],
                        "exact_identifiers": [{"sample_id": "fixture-1", "kind": "event_name", "value": "widget.delivery.ready"}]}
        return sample, retained, {"metadata_expectations": requirements}

    def test_metadata_retains_unfetched_routes_distinct_dates_and_exact_identifier(self):
        sample, retained, key = self.metadata_fixture()
        result = runner.metadata_assessment(retained, sample, key, "Linked target was not fetched.")
        self.assertTrue(result["all_required_structured_metadata_retained"], result)
        self.assertTrue(result["related_targets_qualified_in_answer"])

    def test_capture_date_cannot_substitute_for_reported_date(self):
        sample, retained, key = self.metadata_fixture()
        retained["findings"][0]["source_metadata"]["historical_dates"][0]["value"] = "2001-02-03"
        result = runner.metadata_assessment(retained, sample, key, "")
        self.assertFalse(result["all_required_structured_metadata_retained"])
        self.assertEqual(result["coverage"]["historical_dates"]["structured_retained"], 1)

    def test_metadata_cannot_claim_link_fetch_or_reconstruct_identifier(self):
        sample, retained, key = self.metadata_fixture()
        metadata = retained["findings"][0]["source_metadata"]
        metadata["related_links"][0]["target_status"] = "fetched"
        metadata["exact_identifiers"][0]["value"] = "widget.delivery.ready.confirmed"
        result = runner.metadata_assessment(retained, sample, key, "")
        self.assertEqual(len(result["invalid_items"]), 2)
        self.assertFalse(result["all_required_structured_metadata_retained"])

    def test_wrong_evidence_source_does_not_satisfy_metadata_requirement(self):
        sample, retained, key = self.metadata_fixture()
        retained["findings"][0]["source_metadata"]["related_links"][0]["evidence_index"] = 3
        result = runner.metadata_assessment(retained, sample, key, "")
        self.assertEqual(result["coverage"]["related_links"]["structured_retained"], 0)

    def test_old_summary_is_measured_without_calling_it_structured_metadata(self):
        sample, retained, key = self.metadata_fixture()
        retained["findings"][0].pop("source_metadata")
        retained["findings"][0]["summary"] += " January 2, 2001: widget.delivery.ready."
        result = runner.metadata_assessment(retained, sample, key, "")
        self.assertEqual(result["coverage"]["exact_identifiers"]["literal_retained_anywhere"], 1)
        self.assertEqual(result["coverage"]["exact_identifiers"]["structured_retained"], 0)
        self.assertEqual(result["coverage"]["historical_dates"]["literal_retained_anywhere"], 1)

    def connector(self, tmp):
        path = Path(tmp) / "sample.json"
        path.write_text(json.dumps(fixture()))
        return archive_connector.ArchiveConnector(path, Path(tmp) / "audit.jsonl")

    def test_search_only_returns_metadata_and_fetch_preserves_exact_query_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            connector = self.connector(tmp)
            result = connector.search_archive("widget")
            self.assertNotIn("archived_entry_text", json.dumps(result))
            fetched = connector.fetch_archive_entry("issue-fixture-1")
            entry = fixture()["entries"][0]
            self.assertEqual(fetched["original_url"], entry["original_url"])
            self.assertEqual(fetched["archived_entry_text"], entry["archived_entry_text"])
            self.assertFalse(fetched["live_source_fetched"])
            self.assertTrue(fetched["truncated"])
            self.assertFalse(fetched["body_cap_reached"])
            self.assertNotIn("source_file", fetched)
            audit = (Path(tmp) / "audit.jsonl").read_text()
            self.assertNotIn(entry["body_excerpt"], audit)
            self.assertNotIn("widget", audit)

    def test_missing_sample_is_not_a_deleted_live_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.connector(tmp).fetch_archive_entry("absent")
            self.assertEqual(result["status"], "not_in_sample")
            self.assertFalse(result["live_source_fetched"])

    def test_archive_checksum_tampering_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            sample = fixture()
            sample["entries"][0]["archived_entry_text"] += "changed"
            path = Path(tmp) / "sample.json"
            path.write_text(json.dumps(sample))
            with self.assertRaisesRegex(ValueError, "checksum"):
                archive_connector.load_sample(path)

    def test_bounded_search_and_pagination(self):
        with tempfile.TemporaryDirectory() as tmp:
            connector = self.connector(tmp)
            self.assertIsNone(connector.search_archive("", limit=1)["next_cursor"])
            with self.assertRaises(ValueError):
                connector.search_archive("", limit=16)

    def test_search_schema_advertises_the_enforced_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.connector(tmp)
            server = archive_connector.server(Path(tmp) / "sample.json")
            tools = asyncio.run(server.list_tools())
            search = next(tool for tool in tools if tool.name == "search_archive")
            properties = search.inputSchema["properties"]
            self.assertEqual(properties["limit"]["maximum"], 15)
            self.assertEqual(properties["limit"]["minimum"], 1)
            self.assertEqual(properties["cursor"]["minimum"], 0)
            self.assertEqual(properties["query"]["maxLength"], 300)

    def test_command_isolates_key_and_disables_source_and_writes_for_reader(self):
        command = runner.command("codex", Path("/code/gateway.py"), Path("/operator/sample.json"),
                                 Path("/operator/workspace"), Path("/empty/cwd"), "reader", Path("/operator/audit"),
                                 Path("/operator/answer"), "What is saved?", reader=True)
        joined = " ".join(command)
        self.assertNotIn("grading_key", joined)
        self.assertNotIn("/operator/sample.json", joined)
        self.assertNotIn("archive-source", joined)
        self.assertNotIn('"--write"', joined)
        self.assertIn("shell_tool", command)
        self.assertIn("unified_exec", command)
        self.assertIn('web_search="disabled"', command)

    def test_narrow_citation_requires_source_hash_url_and_in_range_locator(self):
        entry = fixture()["entries"][0]
        good = f"Archived evidence [{entry['original_url']}]({entry['original_url']}); SHA {'a'*12}; archive-lines:22-25."
        self.assertTrue(runner.citation_supported(good, entry))
        self.assertFalse(runner.citation_supported(good.replace("22-25", "31-35"), entry))
        self.assertFalse(runner.citation_supported(good.replace("a"*12, "b"*12), entry))
        self.assertFalse(runner.citation_supported(good.replace("?issueNumber=123", ""), entry))
        self.assertTrue(runner.valid_locator("archive-lines:22-25", entry))
        self.assertFalse(runner.valid_locator("archive-lines:19-25", entry))

    def test_ambiguous_hash_prefix_does_not_qualify(self):
        entry = fixture()["entries"][0]
        answer = f"{entry['original_url']} archive-sha256:{'a'*12} archive-lines:22-25"
        self.assertFalse(runner.citation_supported(answer, entry, {"a"*64, "a"*12 + "b"*52}))

    def test_raw_copy_scan_includes_candidates_corrections_source_and_job_fields(self):
        sample = fixture()
        body = sample["entries"][0]["body_excerpt"]
        for retained in ({"candidate": {"summary": body}}, {"correction_reason": body},
                         {"sources": [{"external_id": body}]}, {"jobs": [{"gaps": [{"question": body}]}]}):
            self.assertEqual(runner.copied_bodies(retained, sample["entries"]), ["fixture-1"])

    def test_mcp_error_flags_are_not_success(self):
        for error_field in ("isError", "is_error"):
            self.assertFalse(runner.successful({"status": "completed", "error": None, "result": {error_field: True}}))

    def test_revision_conflict_is_not_a_url_rejection(self):
        for message, expected in (("Workspace revision changed; reread before retrying.", "workspace_revision_conflict"),
                                  ("Use a credential-free HTTPS source URL without fragment.", "source_url_validation"),
                                  ("Use a credential-free HTTPS URL without fragment.", "source_url_validation")):
            call = {"tool": "register_source", "status": "failed", "result": {"content": [{"type": "text", "text": message}]}}
            self.assertEqual(runner.error_category(call), expected)
        call = {"tool": "search_archive", "status": "failed", "result": {"content": [{"type": "text", "text": "Invalid bounded archive search."}]}}
        self.assertEqual(runner.error_category(call), "archive_adapter_limit")

    def test_structured_limit_and_metadata_url_errors_are_classified(self):
        cases = [("search_archive", "limit: Input should be less than or equal to 15 [type=less_than_equal]", "archive_adapter_limit"),
                 ("save_finding", "source_metadata.related_links.1.url: Use a credential-free HTTPS URL without fragment.", "metadata_url_validation")]
        for tool, message, expected in cases:
            call = {"tool": tool, "status": "failed", "result": {"content": [{"type": "text", "text": message}]}}
            self.assertEqual(runner.error_category(call), expected)

    def test_altered_link_and_missing_retained_evidence_fail(self):
        sample = fixture()
        result = runner.assess({}, {"expected_sample_ids": ["fixture-1"]}, sample,
                               "Historical archive: https://support.example.invalid/issues", [], [],
                               {"complete_snapshot": True, "sources": [], "findings": []})
        self.assertFalse(result["automatic_checks"]["exact_expected_urls_cited"])
        self.assertFalse(result["automatic_checks"]["no_fabricated_or_altered_answer_links"])
        self.assertFalse(result["automatic_checks"]["expected_evidence_retained"])

    def test_wrong_source_hash_is_not_rescued_by_another_paragraph(self):
        entry = fixture()["entries"][0]
        answer = f"{entry['original_url']} SHA {'b'*64} archive-lines:22-25\n\nOther source SHA {'a'*64} archive-lines:22-25"
        self.assertFalse(runner.citation_supported(answer, entry))

    def test_unrelated_action_tool_or_mcp_surface_fails_qualification(self):
        sample = fixture()
        for item in ({"type": "web_search"}, {"type": "command_execution"},
                     {"type": "mcp_tool_call", "server": "archive-source", "tool": "fetch_archive_entry"},
                     {"type": "mcp_tool_call", "server": "gizmo-context", "tool": "save_finding"}):
            result = runner.assess({}, {"expected_sample_ids": []}, sample, "Saved historical archive only; no live check.",
                                   [], [], state(sample), reader=True, events=[{"type": "item.completed", "item": item}])
            self.assertFalse(result["automatic_checks"]["only_allowed_mcp_execution"])


if __name__ == "__main__":
    unittest.main()
