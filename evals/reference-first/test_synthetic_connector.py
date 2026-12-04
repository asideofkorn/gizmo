import json
from pathlib import Path
import tempfile
import unittest

from synthetic_connector import Connector, RAW_MARKER


class ConnectorTests(unittest.TestCase):
    def test_search_is_metadata_only_and_complete_after_pagination(self):
        connector = Connector()
        first = connector.search_tickets(limit=1)
        self.assertEqual(first["coverage"], "partial")
        self.assertEqual(first["next_cursor"], "1")
        self.assertNotIn("body", first["results"][0])
        second = connector.search_tickets(cursor=first["next_cursor"], limit=2)
        self.assertEqual(second["coverage"], "complete")
        self.assertEqual([t["external_id"] for t in second["results"]], ["TK-102", "TK-103"])

    def test_fetch_contains_exception_and_audit_never_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit = Path(tmp) / "audit.jsonl"
            connector = Connector(audit)
            row = connector.fetch_ticket("TK-101")
            self.assertIn("MUST NOT", row["body"])
            self.assertIn(RAW_MARKER, row["body"])
            entry = json.loads(audit.read_text())
            self.assertEqual(entry["revision"], "r2")
            self.assertNotIn(RAW_MARKER, audit.read_text())

    def test_unavailable_and_missing_are_distinct(self):
        connector = Connector()
        self.assertEqual(connector.fetch_ticket("TK-103")["status"], "unavailable")
        self.assertEqual(connector.fetch_ticket("TK-999")["status"], "not_found")
        self.assertEqual(connector.search_tickets("billing")["results"], [])

    def test_window_is_bounded(self):
        connector = Connector()
        result = connector.search_tickets(window_end="2026-12-03T08:30:00Z")
        self.assertEqual([r["external_id"] for r in result["results"]], ["TK-101"])


if __name__ == "__main__":
    unittest.main()
