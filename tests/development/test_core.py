"""Core boundaries and trace semantics on a disposable Git workspace."""
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import fixtures
from core import Core


class CoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        def git(*args):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        git("init")
        git("config", "user.name", "Core Test")
        git("config", "user.email", "core@example.invalid")
        (self.root / ".gizmo-workspace").write_text("synthetic\n")
        git("add", ".gizmo-workspace")
        git("commit", "-m", "Initialize synthetic workspace")
        self.writer = Core(self.root, writable=True, can_execute=True)
        self.reader = Core(self.root)
        self.rev = self.reader.discover()["revision"]

    def test_receipts_coexist_without_turning_feedback_into_decisions(self):
        for method in ("capture_observation", "record_decision", "record_feedback",
                       "report_outcome", "propose_improvement"):
            args = dict(operation_id=method, domain="trials", subject="harbor",
                        text="Search customs forms", sources=["external:call-17#02:10"],
                        expected_revision=self.rev)
            if method == "record_decision":
                args["decided_by"] = "Synthetic lead"
            with self.assertRaises(PermissionError):
                getattr(self.reader, method)(**args)
            first = getattr(self.writer, method)(**args)
            self.assertEqual(first, getattr(self.writer, method)(**args))
            self.rev = first["revision"]
        rows = self.reader.get_context("customs forms", "trials")["matches"]
        self.assertEqual(len(rows), 5)
        self.assertEqual(len({entry["kind"] for entry in rows}), 5)
        self.assertTrue(all(entry["sources"] == ["external:call-17#02:10"] for entry in rows))
        self.assertFalse(self.reader.get_context("unrelated", "trials")["matches"])

    def test_proposal_is_not_a_write_and_execution_needs_confirmation(self):
        preview = {"item": "grinder", "destination": "shelf"}
        with patch("core.inventory_domain.preview", return_value=preview), patch(
            "core.inventory_domain.apply_operation", return_value=preview
        ) as apply:
            yes = fixtures.approval(self.writer)
            p = self.writer.propose_operation("p", "move", preview, self.reader.discover()["revision"])
            args = ("run", "p", p["revision"])
            with self.assertRaises(PermissionError):
                self.writer.execute_operation(*args, confirmed=False)
            with self.assertRaises(PermissionError):
                Core(self.root, writable=True).execute_operation(*args, confirmed=True)
            apply.assert_not_called()
            run = self.writer.execute_operation(*args, confirmed=True, **yes)
            self.assertEqual(run, self.writer.execute_operation(*args, confirmed=True, **yes))
            apply.assert_called_once()
            with self.assertRaises(ValueError):
                self.writer.execute_operation("different", "p", run["revision"], True, **yes)

    def test_empty_workspace_has_no_registered_domain_operations(self):
        discovery = self.reader.discover()
        self.assertEqual(discovery["domains"], ["tasks"])
        self.assertEqual(discovery["registered_operations"], {})

    def test_operation_contracts_are_versioned_and_available_only_to_writers(self):
        from test_inventory_domain import seed_inventory
        with TemporaryDirectory() as directory:
            root = Path(directory)
            seed_inventory(root)
            (root / ".gizmo-workspace").touch()
            for args in (["init"], ["add", "."], ["-c", "user.name=Test", "-c", "user.email=t@test",
                                                   "commit", "-m", "seed"]):
                subprocess.run(["git", "-C", root, *args], check=True, capture_output=True)
            read = Core(root).discover()
            write = Core(root, writable=True).discover()
            import inventory
            self.assertEqual(write["registered_operations"]["inventory"], sorted(inventory.OPERATIONS))
            self.assertIn("capture", write["registered_operations"]["inventory"])
            write = Core(root, writable=True).discover(domain="inventory")
            self.assertEqual(read["domains"], ["inventory", "tasks"])
            self.assertEqual(read["registered_operations"], {})
            self.assertEqual(write["contract_version"], 1)
            schema = write["registered_operations"]["inventory"]
            self.assertIn("event_id", schema["move"]["required"])
            self.assertIn("correction_id", schema["correct"]["required"])

    def test_decision_status_and_outcome_verification_are_explicit(self):
        args = ("trials", "harbor", "Try search", ["external:call-9"])
        proposed = self.writer.record_decision("p", *args, self.rev, decided_by="Synthetic lead")["result"]
        self.assertEqual(proposed["status"], "stated")
        self.assertIsNone(proposed["rationale"])
        self.rev = self.reader.discover()["revision"]
        accepted = self.writer.record_decision("d", *args, self.rev, status="confirmed", decided_by="Synthetic lead",
                                               rationale="Confirmed in review", alternatives=["Wait"])
        self.assertEqual(accepted["result"]["alternatives"], ["Wait"])
        self.assertEqual(accepted["result"]["rationale"], "Confirmed in review")
        self.assertEqual(accepted["result"]["status"], "confirmed")
        self.rev = accepted["revision"]
        with self.assertRaises(ValueError):
            self.writer.record_decision("invalid", *args, self.rev, status="automatic")
        outcome = self.writer.report_outcome("o", *args, self.rev)
        self.assertEqual(outcome["result"]["verification"], "reported")
        verified = self.writer.report_outcome("v", *args, outcome["revision"], verification="verified")
        self.assertEqual(verified["result"]["verification"], "verified")
        with self.assertRaises(ValueError):
            self.writer.report_outcome("invalid-2", *args, verified["revision"], verification="assumed")

    def test_read_only_discovery_and_stale_proposal(self):
        import evolution
        self.assertEqual(set(self.reader.discover()["capabilities"]), {"discover", "get_context", "list_tasks", "find_tasks", "resolve_entity", "identity_questions", "get_capture_receipt", "find_input_captures", "get_image_original", "get_input_passage", "get_capture_skill", "get_upload", *evolution.READ_TOOLS})
        with patch("core.inventory_domain.preview", return_value={"ok": True}):
            yes = fixtures.approval(self.writer)
            p = self.writer.propose_operation("p", "move", {"subject": "fixture"}, self.reader.discover()["revision"])
        next_rev = self.writer.record_feedback("f", "other", "fixture", "reviewed",
                                               ["external:fixture"], p["revision"])["revision"]
        with self.assertRaisesRegex(ValueError, "stale"):
            self.writer.execute_operation("run", "p", next_rev, True, **yes)
