"""Workspace-owned personal tasks, using synthetic inventory and input evidence."""
import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from core import Core


class TaskTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.obs = self.root / "personal/inventory/observations.json"
        self.obs.parent.mkdir(parents=True)
        self.obs.write_text(json.dumps({"schema_version": 1, "records": [
            {"id": "shop-return", "kind": "observation", "raw": "Pending separate task: return brackets to the shop.",
             "status": "pending", "captured_at": "2026-03-04T00:00:00Z", "provenance": ["test"],
             "candidate_item_ids": ["bracket"]},
            {"id": "shop-stock", "kind": "observation", "raw": "Shop shelf looks full.", "status": "pending"}]}))
        (self.root / ".gizmo-workspace").touch()
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Tester", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")
        self.core = Core(self.root, writable=True)
        self.rev = self.core.discover()["revision"]

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.root, *args])

    def test_seeded_lookup_completion_and_reopen_never_rewrite_source(self):
        question = self.core.discover(task="Do I need to return the gasket?")["guidance"]
        self.assertNotIn("capture_task", question["suggested_tools"])
        source_bytes = self.obs.read_bytes()
        plan = "What should I keep in mind when planning weekend errands?"
        self.assertEqual(self.core.get_context(plan, "tasks")["matches"][0]["source_id"], "shop-return")
        self.assertEqual([r["source_id"] for r in self.core.list_tasks()["matches"]], ["shop-return"])
        row, = self.core.get_context("brackets", "tasks")["matches"]
        self.assertEqual(row["source_revision"], self.rev)
        with self.assertRaisesRegex(ValueError, "already has a task.*update_task"):
            self.core.capture_task("duplicate", "shop-return", self.rev, "Return", self.rev)
        self.assertIsNone(row["due_date"])
        self.assertIsNone(row["priority"])
        self.assertEqual(self.core.find_tasks("unrelated")["matches"], [])
        other = self.core.record_feedback("comment", "notes", "other", "Unrelated", ["external:x"], self.rev)
        pinned, = self.core.get_context(row["task_id"], "tasks")["matches"]
        self.assertEqual(pinned["source_revision"], self.rev)
        self.assertEqual(pinned["evidence"]["record"]["provenance"], ["test"])
        done = self.core.set_task_status("finish", row["task_id"], "completed", other["revision"])
        self.assertEqual(done, self.core.set_task_status("finish", row["task_id"], "completed", other["revision"]))
        fresh = Core(self.root)
        self.assertFalse(fresh.list_tasks()["matches"])
        saved, = fresh.list_tasks("completed")["matches"]
        self.assertEqual(saved["source_revision"], self.rev)
        self.assertEqual([e["status"] for e in saved["history"]], ["open", "completed"])
        self.assertEqual(self.git("show", done["revision"] + ":personal/inventory/observations.json"), source_bytes)
        with self.assertRaises(ValueError):
            self.core.set_task_status("again", row["task_id"], "open", self.rev)
        with self.assertRaises(PermissionError):
            fresh.set_task_status("again", row["task_id"], "open", done["revision"])
        self.core.set_task_status("again", row["task_id"], "open", done["revision"])
        self.assertEqual(len(fresh.list_tasks()["matches"]), 1)

    def test_duplicate_capture_names_the_existing_task(self):
        row, = self.core.list_tasks()["matches"]
        with self.assertRaises(ValueError) as caught:
            self.core.capture_task("duplicate", "shop-return", self.rev, "Return", self.rev)
        self.assertIn(row["task_id"], str(caught.exception))
        self.assertIn("open", str(caught.exception))

    def test_unreadable_task_source_preserves_unrelated_domain_matches(self):
        self.obs.write_text('{"schema_version":2,"records":[]}')
        self.git("add", ".")
        self.git("-c", "user.name=Tester", "-c", "user.email=t@example.invalid", "commit", "-qm", "future fixture")
        rev = self.core.discover()["revision"]
        self.core.capture_input("remark", "Observation", "observation", "Pinecone", "full",
                                "Tester", "2026-03-04", ["test"], rev)
        result = self.core.get_context("Pinecone")
        self.assertEqual(len(result["matches"]), 1)
        self.assertIn("tasks", result["domain_errors"])
        with self.assertRaisesRegex(ValueError, "observation format"):
            self.core.get_context("Pinecone", domain="tasks")

    def test_summary_lists_every_task_and_says_what_it_leaves_out(self):
        rev = self.rev
        for n in range(30):
            saved = self.core.capture_input(f"said-{n}", "Mention", "observation", f"Shop errand {n}, due 2026-04-01", "full",
                                            "Tester", "2026-03-04", ["test"], rev)
            extra = {"context": "Fictional detail " * 30, "due_date": "2026-04-01", "due_evidence": "due 2026-04-01"} if n % 2 else {}
            rev = self.core.capture_task(f"task-{n}", saved["result"]["source_id"], saved["revision"], f"Shop errand {n}",
                                         saved["revision"], **extra)["revision"]
        full, short = self.core.list_tasks(), self.core.list_tasks(detail="summary")
        self.assertEqual(self.core.list_tasks(detail="full"), full)
        self.assertNotIn("detail", full)
        self.assertEqual((short["total"], short["revision"], short["status"]), (31, full["revision"], full["status"]))
        # Same tasks, same order, and nothing recorded about dates or priority goes missing.
        for key in ("task_id", "title", "status", "due_date", "priority"):
            self.assertEqual([row.get(key) for row in short["matches"]], [row[key] for row in full["matches"]])
        self.assertEqual([row.get("has_context", False) for row in short["matches"]],
                         [bool(row["context"]) for row in full["matches"]])
        self.assertEqual(set(short["row_fields_left_out"]), {key for row in full["matches"] for key in row}
                         - {"task_id", "title", "status", "due_date", "priority"})
        self.assertLess(len(json.dumps(short)) * 5, len(json.dumps(full)))
        # The way back the note names gives the full row.
        for row in (short["matches"][0], short["matches"][-1]):
            self.assertEqual(self.core.find_tasks(row["task_id"])["matches"],
                             [full_row for full_row in full["matches"] if full_row["task_id"] == row["task_id"]])
        self.assertEqual(self.core.find_tasks("errand", detail="summary")["total"], 30)
        with self.assertRaises(ValueError):
            self.core.list_tasks(detail="short")

    def test_workspace_revision_as_source_revision_names_the_input_revision(self):
        capture = self.core.capture_input("said", "Mention", "observation", "Return the shop bolts",
                                          "full", "Tester", "2026-03-04", ["test"], self.rev)
        source, own = capture["result"]["source_id"], capture["revision"]
        later = self.core.capture_input("other", "Mention", "observation", "Shop is closed Mondays",
                                        "full", "Tester", "2026-03-04", ["test"], own)["revision"]
        with self.assertRaises(ValueError) as caught:
            self.core.capture_task("task", source, later, "Shop bolts", later)
        message = str(caught.exception)
        self.assertIn(own, message)
        self.assertIn("not the workspace revision", message)
        self.assertEqual(self.core.capture_task("task", source, own, "Shop bolts", later)["result"]["source_revision"], own)

    def test_capture_retry_source_validation_and_ambiguity(self):
        capture = self.core.capture_input("said", "Mention", "observation", "Return the shop bolts",
                                          "full", "Tester", "2026-03-04", ["test"], self.rev)
        source, rev = capture["result"]["source_id"], capture["revision"]
        for bad_source, bad_rev in [(source, self.rev), ("nonexistent", rev)]:
            with self.assertRaises(ValueError):
                self.core.capture_task("no", bad_source, bad_rev, "Shop bolts", rev)
        args = ("task", source, rev, "Shop bolts", rev)
        result = self.core.capture_task(*args, context="Next shop visit")
        self.assertEqual(result, self.core.capture_task(*args, context="Next shop visit"))
        with self.assertRaises(ValueError):
            self.core.capture_task("new-id", source, rev, "Shop bolts", result["revision"])
        pinned, = self.core.get_context(result["result"]["task_id"], "tasks")["matches"]
        self.assertEqual(pinned["evidence"]["content"], "Return the shop bolts")
        matches = self.core.find_tasks("shop")
        self.assertEqual(matches["status"], "ambiguous")
        self.assertEqual(len(matches["matches"]), 2)
        with self.assertRaises(ValueError):
            self.core.set_task_status("ambiguous", "shop", "completed", result["revision"])
        self.assertEqual(len(self.core.list_tasks()["matches"]), 2)
