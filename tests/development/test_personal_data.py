"""Regressions for the personal-data gaps G1–G8 found in the 2026-11-30 laptop UAT.

All fixtures are synthetic. Each test names the gap it covers.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import gizmo_core

from core import Core
from store import Conflict

HERE = Path(gizmo_core.RUNTIME)
SESSION = ("[00:10] Speaker A: We talked about the garden shed.\n"
           "[00:20] Speaker B: I will paint the shed on Saturday, it is high priority.\n"
           "[00:30] Speaker B: I also need to call the plumber by 2026-12-05.\n"
           "[00:40] Speaker A: Maybe try a cold-water rinse for the brushes.\n")


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True).stdout


class Workspace(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / ".gizmo-workspace").touch()
        git(self.root, "init", "-q")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")
        self.core = Core(self.root, writable=True)

    def rev(self):
        return self.core.discover()["revision"]

    def capture(self, op, content=SESSION, **extra):
        args = dict(operation_id=op, title=f"Synthetic session {op}", input_type="call-transcript",
                    content=content, coverage="full", author="Synthetic recorder", captured="2026-11-01",
                    tags=["synthetic"], expected_revision=self.rev())
        args.update(extra)
        return args, self.core.capture_input(**args)


class WithdrawalTests(Workspace):
    """G1: withdraw an input everywhere Core reads, then purge it from history."""

    def test_withdraw_hides_content_scrubs_receipt_and_lists_dependents(self):
        args, receipt = self.capture("alpha", content="Unique withdrawn phrase zephyrine.\n")
        source = receipt["result"]["source_id"]
        path = receipt["result"]["path"]
        task = self.core.capture_task("t1", source, receipt["revision"], "Follow up", self.rev())
        decision = self.core.record_decision("d1", "general", "plan", "Keep going", [source], self.rev(),
                                             decided_by="Synthetic user")
        withdrawn = self.core.withdraw_input("w1", source, "User asked to remove it.", self.rev())
        tomb = withdrawn["result"]
        self.assertEqual(tomb["status"], "withdrawn")
        for private in ("title", "tags", "author", "source-url"):
            self.assertNotIn(private, tomb)
        self.assertEqual(tomb["dependents"]["tasks"], [task["result"]["task_id"]])
        self.assertEqual(tomb["dependents"]["records"], [decision["result"]["source_id"]])
        self.assertEqual(withdrawn, self.core.withdraw_input("w1", source, "User asked to remove it.", self.rev()))
        with self.assertRaisesRegex(ValueError, "already withdrawn"):
            self.core.withdraw_input("w2", source, "Again", self.rev())

        fresh = Core(self.root)
        self.assertNotIn(path, fresh.store.read()[1].paths("inputs/"))
        exact = fresh.get_context(source, "inputs")["matches"]
        self.assertEqual([(m["source_id"], m["status"]) for m in exact], [(source, "withdrawn")])
        self.assertNotIn("content", exact[0])
        self.assertEqual(fresh.get_context("zephyrine", "inputs")["matches"], [])
        pinned, = fresh.get_context(task["result"]["task_id"], "tasks")["matches"]
        self.assertEqual(pinned["evidence"], {"withdrawn": True})

        retry = self.core.capture_input(**args)
        self.assertEqual(retry["result"]["status"], "withdrawn")
        self.assertEqual(retry["revision"], withdrawn["revision"])
        with self.assertRaises(Conflict):
            self.core.capture_input(**{**args, "content": "Changed"})
        with self.assertRaisesRegex(ValueError, "withdrawn"):
            self.core.capture_task("t2", source, receipt["revision"], "Other", self.rev(), locator="[00:10]")
        with self.assertRaisesRegex(ValueError, "withdrawn"):
            self.core.record_feedback("f1", "general", "plan", "Note", [source], self.rev())
        with self.assertRaises(PermissionError):
            Core(self.root).withdraw_input("w3", source, "Reader", self.rev())

    def test_purge_erases_history_and_keeps_other_receipts_and_evidence(self):
        a_args, a = self.capture("alpha", content="Erase me: quillberry.\n")
        b_args, b = self.capture("bravo")
        blob = git(self.root, "rev-parse", f"gizmo-core-state:{a['result']['path']}").decode().strip()
        task = self.core.capture_task("t1", b["result"]["source_id"], b["revision"], "Paint the shed",
                                      self.rev(), locator="[00:20]")
        self.core.withdraw_input("w1", a["result"]["source_id"], "User request.", self.rev())
        report = self.core.store.purge_withdrawn()
        self.assertTrue(report["verified_absent"])
        self.assertGreater(report["rewritten_commits"], 0)
        missing = subprocess.run(["git", "-C", str(self.root), "cat-file", "-e", blob], capture_output=True)
        self.assertNotEqual(missing.returncode, 0)
        for commit in git(self.root, "rev-list", "--all").decode().split():
            shown = subprocess.run(["git", "-C", str(self.root), "show", f"{commit}:.gizmo-core/state.json"],
                                   capture_output=True)
            self.assertNotIn(b"Synthetic session alpha", shown.stdout)
        fresh = Core(self.root, writable=True)
        retry = fresh.capture_input(**b_args)
        self.assertEqual(retry["result"], b["result"])
        exact, = fresh.get_context(b["result"]["source_id"], "inputs")["matches"]
        self.assertEqual(exact["content"], SESSION)
        self.assertEqual(exact["revision"], retry["revision"])
        pinned, = fresh.get_context(task["result"]["task_id"], "tasks")["matches"]
        self.assertEqual(pinned["evidence"]["content"], SESSION)
        self.assertEqual(fresh.capture_input(**a_args)["result"]["status"], "withdrawn")
        self.assertEqual(self.core.store.purge_withdrawn()["rewritten_commits"], 0)

    def test_purge_refuses_when_another_ref_holds_the_content(self):
        _, a = self.capture("alpha", content="Merged content.\n")
        git(self.root, "branch", "copy", "gizmo-core-state")
        self.core.withdraw_input("w1", a["result"]["source_id"], "User request.", self.rev())
        with self.assertRaisesRegex(ValueError, "refs/heads/copy"):
            self.core.store.purge_withdrawn()


class CommitmentTests(Workspace):
    """G2 and G3: several commitments per source; priority and dates only when stated."""

    def test_locators_allow_several_tasks_and_keep_retries_idempotent(self):
        _, receipt = self.capture("session")
        source, rev = receipt["result"]["source_id"], receipt["revision"]
        first = self.core.capture_task("paint", source, rev, "Paint the shed", self.rev(), locator="[00:20]")
        again = self.core.capture_task("paint", source, rev, "Paint the shed", self.rev(), locator="[00:20]")
        self.assertEqual(first, again)
        second = self.core.capture_task("plumber", source, rev, "Call the plumber", self.rev(), locator="[00:30]")
        self.assertNotEqual(first["result"]["task_id"], second["result"]["task_id"])
        self.assertEqual(second["result"]["locator"], "[00:30]")
        with self.assertRaisesRegex(ValueError, "already has a task") as refused:
            self.core.capture_task("dup", source, rev, "Paint", self.rev(), locator="[00:20]")
        # The caller already gave a locator: point to a different one, or to update_task to correct it.
        message = str(refused.exception)
        self.assertIn(first["result"]["task_id"], message)
        self.assertIn("different locator", message)
        self.assertIn("update_task", message)
        self.assertNotIn("supply a locator", message)
        self.assertEqual(len(self.core.list_tasks()["matches"]), 2)

    def test_priority_and_due_date_require_the_sources_words(self):
        _, receipt = self.capture("session")
        source, rev = receipt["result"]["source_id"], receipt["revision"]
        with self.assertRaisesRegex(ValueError, "priority_evidence"):
            self.core.capture_task("p1", source, rev, "Paint", self.rev(), locator="[00:20]", priority="high")
        with self.assertRaisesRegex(ValueError, "does not appear"):
            self.core.capture_task("p2", source, rev, "Paint", self.rev(), locator="[00:20]", priority="high",
                                   priority_evidence="urgent, do it first")
        with self.assertRaisesRegex(ValueError, "due_evidence"):
            self.core.capture_task("p3", source, rev, "Plumber", self.rev(), locator="[00:30]", due_date="2026-12-05")
        ok = self.core.capture_task("p4", source, rev, "Paint", self.rev(), locator="[00:20]", priority="high",
                                    priority_evidence="it is  HIGH priority")
        self.assertEqual(ok["result"]["priority_evidence"], "it is  HIGH priority")
        dated = self.core.capture_task("p5", source, rev, "Plumber", self.rev(), locator="[00:30]",
                                       due_date="2026-12-05", due_evidence="by 2026-12-05")
        self.assertEqual(dated["result"]["due_date"], "2026-12-05")


class DecisionTests(Workspace):
    """G4: decisions record who proposed and who decided."""

    def test_attribution_is_required_and_preserved(self):
        _, receipt = self.capture("session")
        source = receipt["result"]["source_id"]
        with self.assertRaisesRegex(ValueError, "decided_by"):
            self.core.record_decision("d1", "general", "brushes", "Rinse cold", [source], self.rev())
        with self.assertRaisesRegex(ValueError, "proposed"):
            self.core.record_decision("d2", "general", "brushes", "Rinse cold", [source], self.rev(),
                                      status="proposed", decided_by="Speaker B")
        suggestion = self.core.record_decision("d3", "general", "brushes", "Try a cold-water rinse", [source],
                                               self.rev(), status="proposed", proposed_by="Speaker A")
        self.assertEqual(suggestion["result"]["proposed_by"], "Speaker A")
        self.assertIsNone(suggestion["result"]["decided_by"])
        decided = self.core.record_decision("d4", "general", "shed", "Paint on Saturday", [source], self.rev(),
                                            proposed_by="Speaker B", decided_by="Speaker B")
        self.assertEqual(decided["result"]["decided_by"], "Speaker B")


class SearchTests(Workspace):
    """G5: passages with locations, matched terms, partial status and exact-ID misses."""

    def test_passages_terms_partial_status_and_id_misses(self):
        _, receipt = self.capture("session")
        for n in range(27):
            self.capture(f"note-{n}", content=f"Line one.\nThe shed needs paint, note {n}.\n")
        result = self.core.get_context("shed paint", "inputs")
        self.assertEqual(result["status"], "candidates")
        self.assertEqual(len(result["matches"]), 20)
        later = self.core.get_context("shed paint", "inputs", offset=result["next_offset"])
        self.assertEqual(len({r["source_id"] for r in result["matches"] + later["matches"]}), 28)
        self.assertTrue(result["truncated"])
        session = next(m for m in self.core.get_context("plumber", "inputs")["matches"])
        self.assertEqual(session["passages"], [{"line": 3, "text": "[00:30] Speaker B: I also need to call the plumber by 2026-12-05."}])
        self.assertEqual(session["matched_terms"], ["plumber"])
        self.core.record_decision("quay", "general", "Quayside rollout", "Delay matching", [receipt["result"]["source_id"]],
                                  self.rev(), decided_by="Speaker B")
        partial = self.core.get_context("What did we decide for the Lighthouse rollout?")
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["matches"][0]["missing_terms"], ["lighthouse"])
        full = self.core.get_context("What did we decide for the Quayside rollout?")
        self.assertEqual(full["status"], "candidates")
        self.capture("generic", content="Decision: keep the gate closed.\n")
        noise = self.core.get_context("Lighthouse rollout decision", "inputs")
        self.assertNotIn("Synthetic session generic", [m["title"] for m in noise["matches"]])
        unknown = self.core.get_context("input-" + "ab" * 32)
        self.assertEqual((unknown["status"], unknown["matches"]), ("no_match", []))


class FieldTests(Workspace):
    """G6: field meaning, tag hygiene, source references, provisional domains and error text."""

    def test_ingested_tags_sources_domains_and_messages(self):
        _, receipt = self.capture("session")
        row = receipt["result"]
        self.assertEqual(row["captured"], "2026-11-01")
        self.assertRegex(row["ingested"], r"^\d{4}-\d{2}-\d{2}$")
        for tag in ("local-file:/Users/someone/notes.md", "~/notes.md", "/tmp/a.md", "file:///x"):
            with self.assertRaisesRegex(ValueError, "local path"):
                self.capture("bad-" + str(abs(hash(tag))), tags=[tag])
        source = row["source_id"]
        with self.assertRaisesRegex(ValueError, "capture_input"):
            self.core.record_feedback("f1", "general", "s", "t", ["User said so in this conversation."], self.rev())
        for good in ([source], ["https://example.test/a"], ["external:call-9"]):
            self.core.record_feedback("ok-" + good[0][:8], "general", "s", "t", good, self.rev())
        custom = self.core.capture_observation("o1", "garden", "shed", "Needs paint", [source], self.rev())
        self.assertEqual(custom["result"]["domain_status"], "provisional")
        found = self.core.discover()
        self.assertIn("garden", found["provisional_domains"])
        self.assertNotIn("garden", found["domains"])
        with self.assertRaisesRegex(ValueError, "input source ID or an inventory observation"):
            self.core.capture_task("t1", "no-such-source", self.rev(), "Task", self.rev())
        with self.assertRaisesRegex(ValueError, "Unsupported operation 'delete_input'.*withdraw_input"):
            self.core.propose_operation("p1", "delete_input", {}, self.rev())


class SensitivityTests(Workspace):
    """G7: sensitive inputs return only matching passages from searches."""

    def test_sensitive_inputs_have_no_leading_excerpt(self):
        content = "Private opening line about medication.\nThe shed needs paint.\n"
        _, receipt = self.capture("private", content=content, sensitivity="sensitive")
        self.assertEqual(receipt["result"]["sensitivity"], "sensitive")
        match, = self.core.get_context("shed", "inputs")["matches"]
        self.assertNotIn("excerpt", match)
        self.assertEqual([p["text"] for p in match["passages"]], ["The shed needs paint."])
        self.assertIn("If the user asks for more", match["read_more"])
        exact, = self.core.get_context(receipt["result"]["source_id"], "inputs")["matches"]
        self.assertEqual(exact["content"], content)


class DiagnosticsTests(Workspace):
    """G8: content-free JSON diagnostics on stderr."""

    def test_cli_emits_events_without_arguments(self):
        secret = "Zebra-quartz private remark"
        env = {**os.environ, "PYTHONPATH": str(HERE)}
        run = subprocess.run([sys.executable, str(HERE / "gateway.py"), "--workspace", str(self.root), "call",
                              "get_context", json.dumps({"query": secret})], capture_output=True, text=True, env=env)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("Zebra", run.stderr)
        events = [json.loads(line) for line in run.stderr.splitlines() if line.startswith("{")]
        start = next(e for e in events if e["event"] == "start")
        self.assertEqual(start["profile"], "read")
        self.assertRegex(start["workspace"], r"^[0-9a-f]{12}$")
        call = next(e for e in events if e["event"] == "call")
        self.assertEqual((call["tool"], call["outcome"]), ("get_context", "ok"))
        self.assertIn("duration_ms", call)
        failed = subprocess.run([sys.executable, str(HERE / "gateway.py"), "--workspace", str(self.root), "call",
                                 "get_context", json.dumps({"query": " "})], capture_output=True, text=True, env=env)
        error = next(json.loads(l) for l in failed.stderr.splitlines() if l.startswith('{"event": "call"'))
        self.assertEqual((error["outcome"], error["error_category"]), ("error", "ValueError"))



class IdentifierTests(Workspace):
    """G11 (interim): clients are told to keep IDs opaque, and purge reports the IDs it keeps."""

    def test_instructions_require_opaque_ids_and_purge_reports_kept_ids(self):
        from gateway import build_server
        server = build_server(self.root, writable=True, can_execute=False)
        self.assertIn("opaque", server.instructions)
        _, receipt = self.capture("named-after-a-topic", content="Body.\n")
        self.core.withdraw_input("w-1", receipt["result"]["source_id"], "Remove.", self.rev())
        report = self.core.store.purge_withdrawn()
        self.assertEqual(report["kept_operation_ids"], 2)

class CorrectionTests(Workspace):
    """G9: correct a saved record by superseding it, and edit a task with a reason."""

    def setUp(self):
        super().setUp()
        _, receipt = self.capture("session")
        self.source, self.source_rev = receipt["result"]["source_id"], receipt["revision"]

    def test_correction_supersedes_and_keeps_attribution_rules(self):
        first = self.core.record_decision("d1", "general", "shed", "Paint on Sunday", [self.source], self.rev(),
                                          proposed_by="Speaker B", decided_by="Speaker B")
        with self.assertRaisesRegex(ValueError, "proposed"):
            self.core.correct_record("c0", "d1", "Wrong status", self.rev(), status="proposed")
        fixed = self.core.correct_record("c1", "d1", "Transcript says Saturday.", self.rev(), text="Paint on Saturday")
        row = fixed["result"]
        self.assertEqual((row["source_id"], row["supersedes"], row["text"]), ("c1", "d1", "Paint on Saturday"))
        self.assertEqual((row["decided_by"], row["correction_reason"]), ("Speaker B", "Transcript says Saturday."))
        self.assertEqual(fixed, self.core.correct_record("c1", "d1", "Transcript says Saturday.", self.rev(),
                                                         text="Paint on Saturday"))
        found = self.core.get_context("shed")["matches"]
        self.assertEqual([m["source_id"] for m in found if m.get("kind") == "decision"], ["c1"])
        old, = self.core.get_context("d1")["matches"]
        self.assertEqual(old["superseded_by"], "c1")
        self.capture("noise-d1", content="Mentions d1 and c1 in passing.\n")
        latest, = self.core.get_context("c1")["matches"]
        self.assertEqual(latest["source_id"], "c1")
        with self.assertRaisesRegex(ValueError, "latest"):
            self.core.correct_record("c2", "d1", "Again", self.rev(), text="Other")
        with self.assertRaisesRegex(ValueError, "Supply at least one") as refused:
            self.core.correct_record("c3", "c1", "Nothing", self.rev())
        for field in ("subject", "text", "sources", "status", "rationale", "alternatives", "proposed_by",
                      "decided_by", "verification"):
            self.assertIn(field, str(refused.exception), "the refusal names the fields that can be corrected")
        self.assertEqual(first["result"]["text"], "Paint on Sunday")

    def test_correcting_an_id_that_is_not_a_record_names_the_right_tool(self):
        task = self.core.capture_task("t1", self.source, self.source_rev, "Paint", self.rev())
        entity = self.core.capture_entity("e1", "Maple Lane", [self.source], self.rev(), kind="place")
        handle = entity["result"]["entity_id"]
        for record_id, tool in ((task["result"]["task_id"], "update_task"), (handle, "correct_entity"),
                                (self.source, "version_of_source_id"), ("no-such-record", "get_context")):
            with self.assertRaisesRegex(ValueError, tool):
                self.core.correct_record("c9", record_id, "Fix", self.rev(), text="Other")

    def test_task_update_clears_invented_fields_and_records_history(self):
        task = self.core.capture_task("t1", self.source, self.source_rev, "Paint", self.rev(), locator="[00:20]",
                                      priority="high", priority_evidence="it is high priority")
        task_id = task["result"]["task_id"]
        with self.assertRaisesRegex(ValueError, "due_evidence"):
            self.core.update_task("u0", task_id, "Add date", self.rev(), due_date="2026-12-05")
        updated = self.core.update_task("u1", task_id, "Priority was not stated by the user.", self.rev(),
                                        title="Paint the shed", clear=["priority"])
        row = updated["result"]
        self.assertEqual((row["title"], row["priority"], row["status"]), ("Paint the shed", None, "open"))
        self.assertNotIn("priority_evidence", row)
        change = row["history"][-1]
        self.assertEqual((change["operation_id"], change["reason"]), ("u1", "Priority was not stated by the user."))
        self.assertEqual(sorted(change["changed"]), ["priority", "title"])
        with self.assertRaisesRegex(ValueError, "Supply at least one"):
            self.core.update_task("u2", task_id, "Nothing", self.rev())

    def test_task_update_evidence_ignores_typographic_punctuation(self):
        _, receipt = self.capture("typeset", content="[00:10] Speaker A: Sweep the porch — it’s due "
                                                     "“next Friday”, 2026‑12‑11.\n")
        source = receipt["result"]["source_id"]
        task = self.core.capture_task("t2", source, receipt["revision"], "Sweep the porch", self.rev())
        task_id = task["result"]["task_id"]
        # Apps often retype curly quotes, dashes and non-breaking hyphens as plain ASCII.
        dated = self.core.update_task("u3", task_id, "Source states the date.", self.rev(), due_date="2026-12-11",
                                      due_evidence="porch - it's due \"next Friday\", 2026-12-11")
        self.assertEqual(dated["result"]["due_date"], "2026-12-11")
        with self.assertRaisesRegex(ValueError, "does not appear") as refused:
            self.core.update_task("u4", task_id, "Guess", self.rev(), priority="high",
                                  priority_evidence="urgent")
        # update_task takes no source ID, so the refusal names the source the words must come from.
        self.assertIn(source, str(refused.exception))
        self.assertIn("omit priority", str(refused.exception))


class RecordWithdrawalTests(Workspace):
    """G10: withdraw derived records and tasks, alone or with their input, and purge them."""

    def setUp(self):
        super().setUp()
        _, receipt = self.capture("session")
        self.source, self.source_rev = receipt["result"]["source_id"], receipt["revision"]

    def test_withdraw_record_chain_and_task(self):
        self.core.record_decision("d1", "general", "shed", "Paint on Sunday", [self.source], self.rev(),
                                  decided_by="Speaker B")
        self.core.correct_record("c1", "d1", "Saturday per transcript.", self.rev(), text="Paint on Saturday")
        self.core.record_feedback("f1", "general", "shed", "Looks right", ["c1"], self.rev())
        task = self.core.capture_task("t1", self.source, self.source_rev, "Paint", self.rev(), locator="[00:20]")
        gone = self.core.withdraw_record("w1", "c1", "User asked to remove it.", self.rev())["result"]
        self.assertEqual(sorted(gone["withdrawn"]), ["c1", "d1"])
        self.assertEqual(gone["dependents"]["records"], ["f1"])
        for key in ("text", "subject"):
            self.assertNotIn(key, gone)
        self.assertFalse([m for m in self.core.get_context("Saturday Sunday")["matches"] if m.get("kind") == "decision"])
        tomb, = self.core.get_context("d1")["matches"]
        self.assertEqual(tomb["status"], "withdrawn")
        self.assertNotIn("text", tomb)
        with self.assertRaisesRegex(ValueError, "withdrawn"):
            self.core.record_feedback("f2", "general", "shed", "More", ["d1"], self.rev())
        retry = self.core.record_decision("d1", "general", "shed", "Paint on Sunday", [self.source], self.rev(),
                                          decided_by="Speaker B")
        self.assertEqual(retry["result"]["status"], "withdrawn")
        task_id = task["result"]["task_id"]
        self.core.withdraw_record("w2", task_id, "Not a real commitment.", self.rev())
        self.assertEqual(self.core.list_tasks()["matches"], [])
        with self.assertRaises(ValueError):
            self.core.set_task_status("s1", task_id, "completed", self.rev())
        with self.assertRaisesRegex(ValueError, "already withdrawn"):
            self.core.withdraw_record("w3", task_id, "Again", self.rev())

    def test_input_withdrawal_can_include_dependents(self):
        task = self.core.capture_task("t1", self.source, self.source_rev, "Paint", self.rev(), locator="[00:20]")
        self.core.record_decision("d1", "general", "shed", "Paint on Saturday", [self.source], self.rev(),
                                  decided_by="Speaker B")
        result = self.core.withdraw_input("w1", self.source, "Remove everything from this session.", self.rev(),
                                          include_dependents=True)["result"]
        self.assertEqual(result["withdrawn_dependents"], {"tasks": [task["result"]["task_id"]], "records": ["d1"]})
        self.assertEqual(self.core.list_tasks()["matches"], [])
        self.assertEqual(self.core.get_context("d1")["matches"][0]["status"], "withdrawn")

    def test_purge_scrubs_withdrawn_records_from_history(self):
        self.core.record_decision("d1", "general", "shed", "Secret plan quillon", [self.source], self.rev(),
                                  decided_by="Speaker B")
        task = self.core.capture_task("t1", self.source, self.source_rev, "Private errand vorpal", self.rev(),
                                      locator="[00:20]")
        self.core.set_task_status("s1", task["result"]["task_id"], "completed", self.rev())
        keep = self.core.record_feedback("f1", "general", "shed", "Unrelated note", [self.source], self.rev())
        self.core.withdraw_record("w1", "d1", "Remove.", self.rev())
        self.core.withdraw_record("w2", task["result"]["task_id"], "Remove.", self.rev())
        report = self.core.store.purge_withdrawn()
        self.assertTrue(report["verified_absent"])
        self.assertEqual(report["withdrawn_records"], 2)
        for commit in git(self.root, "rev-list", "--all").decode().split():
            shown = subprocess.run(["git", "-C", str(self.root), "show", f"{commit}:.gizmo-core/state.json"],
                                   capture_output=True).stdout
            self.assertNotIn(b"quillon", shown)
            self.assertNotIn(b"vorpal", shown)
        fresh = Core(self.root, writable=True)
        again = fresh.record_feedback("f1", "general", "shed", "Unrelated note", [self.source], fresh.discover()["revision"])
        # Purge remaps commit IDs; everything else in the kept receipt is unchanged.
        strip = lambda row: {k: v for k, v in row.items() if k != "base_revision"}
        self.assertEqual(strip(again["result"]), strip(keep["result"]))
        self.assertNotEqual(again["result"]["base_revision"], keep["result"]["base_revision"])
        self.assertEqual(git(self.root, "cat-file", "-t", again["result"]["base_revision"]).strip(), b"commit")
        self.assertEqual(fresh.record_decision("d1", "general", "shed", "Secret plan quillon", [self.source],
                                               fresh.discover()["revision"], decided_by="Speaker B")["result"]["status"], "withdrawn")
        exact, = fresh.get_context(self.source, "inputs")["matches"]
        self.assertEqual(exact["content"], SESSION)

if __name__ == "__main__":
    unittest.main()
