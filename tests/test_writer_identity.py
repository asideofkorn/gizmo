"""Every write records its writer: the agent and session, each labelled with its source. Fictional workspaces only.

The table tests run each write operation under each identity source (server-established, caller-stated,
missing) on the Git store and, with GIZMO_TEST_PG_DSN set, on the PostgreSQL store, against the real Core and
Evolution classes. The writer is provenance only: the impersonation tests show a write claiming to be the
owner or another agent gains nothing.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from uuid import uuid4

import gizmo_core

from core import Core
from evolution import Evolution, digest
import provenance
import request_metrics
from store import Conflict
import test_evolution
from test_evolution import OLD, owner_word

RUNTIME = Path(gizmo_core.RUNTIME)
CONNECTION = provenance.connection_id()

# Identity sources: what the connection carries (provenance.CLIENT) and the writer each must produce.
SOURCES = {
    "server_oauth": (dict(name="fixture-desktop", version="3.1", meta={"gizmo/app": "fixture-relay"},
                          oauth_client="fixture-connector"),
                     {"agent": "oauth-client:fixture-connector", "agent_source": "server", "agent_via": "oauth_client",
                      "session": "unknown", "session_source": "unknown"}),
    "server_config": (dict(name="fixture-desktop", version="3.1", configured_agent="fixture-worker"),
                      {"agent": "fixture-worker", "agent_source": "server", "agent_via": "server_config",
                       "session": CONNECTION, "session_source": "server", "session_via": "connection"}),
    "caller_relay": (dict(name="fixture-desktop", version="3.1", meta={"gizmo/app": "fixture-relay"}),
                     {"agent": "fixture-relay", "agent_source": "caller", "agent_via": "relay_app",
                      "session": CONNECTION, "session_source": "server", "session_via": "connection"}),
    "caller_client_info": (dict(name="fixture-desktop", version="3.1"),
                           {"agent": "fixture-desktop 3.1", "agent_source": "caller", "agent_via": "client_info",
                            "session": CONNECTION, "session_source": "server", "session_via": "connection"}),
    "missing": (None, {"agent": "unknown", "agent_source": "unknown",
                       "session": CONNECTION, "session_source": "server", "session_via": "connection"}),
}
# Prerequisite writes run as this agent, so a cell proves its writer was not copied from an earlier write.
SETUP = dict(name="fixture-setup", version="0", configured_agent="fixture-setup")


def client(spec):
    if spec is None:
        return None
    spec = dict(spec)
    return provenance.connection(spec.pop("name"), spec.pop("version"), spec.pop("meta", None), **spec)


class As:
    """Run a block as one connection, as the gateway does for one tool call."""

    def __init__(self, spec):
        self.value = client(spec)

    def __enter__(self):
        self.token = provenance.CLIENT.set(self.value)

    def __exit__(self, *exc):
        provenance.CLIENT.reset(self.token)


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def git_workspace(parent):
    root = Path(parent) / "git-ws"
    root.mkdir()
    (root / ".gizmo-workspace").touch()
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "seed")
    return root


def pg_workspace(parent):
    from postgres_store import PostgresStore
    root = Path(parent) / "pg-ws"
    PostgresStore.initialize(root, os.environ["GIZMO_TEST_PG_DSN"], "synthetic-writer-" + uuid4().hex,
                             dsn_env="GIZMO_TEST_PG_DSN")
    return root


def same_writer(test, found, expected):
    test.assertIsInstance(found, dict)
    test.assertEqual({k: v for k, v in found.items() if k != "at"}, expected)
    test.assertRegex(found["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def write_counts(call):
    """The write_ counts one call leaves in its metrics, whether or not it ends in a conflict."""
    attempt = request_metrics.Attempt("fixture")
    token = request_metrics.CURRENT.set(attempt)
    try:
        call()
    except Conflict:
        pass
    finally:
        request_metrics.CURRENT.reset(token)
    return {k: v for k, v in attempt.counts.items() if k.startswith("write_")}


class WriterTable:
    """Write operation × identity source, against one store kind (make_workspace)."""

    make_workspace = None

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(provenance.AGENT_ENV, None)
        self.root = type(self).make_workspace(temp.name)
        self.core = Core(self.root, writable=True)
        self.e = Evolution(self.root, writable=True, can_execute=True)
        self.n = 0
        with As(SETUP):
            self.e.bootstrap_domain("op-boot", "people", OLD, "reviewed fictional contract", self.erev())

    def rev(self):
        return self.core.store.read()[0]

    def erev(self):
        return self.e.store.read()[0]

    def op(self):
        self.n += 1
        return f"op-{self.n}"

    # ---- prerequisites, written as SETUP -------------------------------------------------------------------
    def source(self):
        with As(SETUP):
            saved = self.core.capture_input(operation_id=self.op(), title="Fictional note", input_type="observation",
                                            content="Rowan tidies shelf 3 on Mondays.\nRowan works at Example Labs.",
                                            author="Fixture author", captured="2026-12-01", coverage="full",
                                            tags=["fixture"], expected_revision=self.rev())
        return saved["result"]["source_id"], saved["revision"]

    def note(self):
        source, _ = self.source()
        with As(SETUP):
            op = self.op()
            self.core.capture_observation(op, "fixture", "Shelf", "Rowan tidies shelf 3.", [source], self.rev())
        return op

    def task(self):
        source, revision = self.source()
        with As(SETUP):
            return self.core.capture_task(self.op(), source, revision, "Tidy shelf 3", self.rev(),
                                          locator="line 1")["result"]["task_id"]

    def claim(self):
        source, revision = self.source()
        with As(SETUP):
            return self.e.capture_claim(self.op(), "people", "Rowan", "employer", "Example Labs",
                                        [{"source_id": source, "revision": revision, "locator": "line 2"}],
                                        self.erev())["result"]["claim_id"]

    # ---- operations: each returns (store, operation key, the writer stored inline on the record or None) ---
    def capture_input(self):
        op = self.op()
        saved = self.core.capture_input(operation_id=op, title="Fictional note", input_type="observation",
                                        content=f"A fictional fact {op}.", author="Fixture author",
                                        captured="2026-12-01", coverage="full", tags=["fixture"],
                                        expected_revision=self.rev())
        sid = saved["result"]["source_id"]
        return self.core.store, op, self.core.store.read()[1]["inputs"][sid]["writer"]

    def capture_observation(self):
        source, _ = self.source()
        op = self.op()
        self.core.capture_observation(op, "fixture", "Shelf", "Rowan tidies shelf 3.", [source], self.rev())
        return self.core.store, op, self.core.store.read()[1]["events"][op]["writer"]

    def record_decision(self):
        source, _ = self.source()
        op = self.op()
        self.core.record_decision(op, "fixture", "Shelf", "Tidy it on Mondays.", [source], self.rev(),
                                  status="proposed")
        return self.core.store, op, self.core.store.read()[1]["events"][op]["writer"]

    def _event(self, method):
        source, _ = self.source()
        op = self.op()
        getattr(self.core, method)(op, "fixture", "Shelf", "Tidied on Monday.", [source], self.rev())
        return self.core.store, op, self.core.store.read()[1]["events"][op]["writer"]

    def record_feedback(self):
        return self._event("record_feedback")

    def report_outcome(self):
        return self._event("report_outcome")

    def propose_improvement(self):
        return self._event("propose_improvement")

    def capture_entity(self):
        source, _ = self.source()
        op = self.op()
        self.core.capture_entity(operation_id=op, label=f"Fictional shelf {self.n}", kind="place", sources=[source],
                                 expected_revision=self.rev())
        return self.core.store, op, None  # an entity carries no writer of its own; its receipt does

    def correct_record(self):
        record = self.note()
        op = self.op()
        self.core.correct_record(op, record, "Wording", self.rev(), text="Rowan tidies shelf 3 weekly.")
        return self.core.store, op, self.core.store.read()[1]["events"][op]["writer"]

    def capture_task(self):
        source, revision = self.source()
        op = self.op()
        task = self.core.capture_task(op, source, revision, "Tidy shelf 3", self.rev(), locator="line 1")
        row = self.core.store.read()[1]["personal_tasks"][task["result"]["task_id"]]
        return self.core.store, op, row["history"][-1]["writer"]

    def update_task(self):
        task = self.task()
        op = self.op()
        self.core.update_task(op, task, "fixture rename", self.rev(), title="Tidy shelf 3 twice")
        return self.core.store, op, self.core.store.read()[1]["personal_tasks"][task]["history"][-1]["writer"]

    def set_task_status(self):
        task = self.task()
        op = self.op()
        self.core.set_task_status(op, task, "completed", self.rev())
        return self.core.store, op, self.core.store.read()[1]["personal_tasks"][task]["history"][-1]["writer"]

    def withdraw_record(self):
        record = self.note()
        op = self.op()
        self.core.withdraw_record(op, record, "Fictional withdrawal", self.rev())
        return self.core.store, op, self.core.store.read()[1]["withdrawn_records"][record]["writer"]

    def withdraw_input(self):
        source, _ = self.source()
        op = self.op()
        self.core.withdraw_input(op, source, "Fictional withdrawal", self.rev())
        return self.core.store, op, self.core.store.read()[1]["withdrawn_inputs"][source]["writer"]

    def capture_claim(self):
        source, revision = self.source()
        op = self.op()
        claim = self.e.capture_claim(op, "people", "Rowan", "employer", "Example Labs",
                                     [{"source_id": source, "revision": revision, "locator": "line 2"}],
                                     self.erev())["result"]["claim_id"]
        return self.e.store, "evolution/" + digest([None, op]), self.e.store.read()[1]["claims"][claim]["versions"][-1]["writer"]

    def update_claim(self):
        claim = self.claim()
        source, revision = self.source()
        op = self.op()
        self.e.update_claim(op, claim, [{"source_id": source, "revision": revision, "locator": "line 2"}],
                            "The note said so", self.erev(), value="Sample Studio")
        return self.e.store, "evolution/" + digest([None, op]), self.e.store.read()[1]["claims"][claim]["versions"][-1]["writer"]

    def propose_claim(self):
        source, revision = self.source()
        op = self.op()
        # A distinct value per cell: an identical waiting proposal is answered with the first one.
        result = self.e.capture_claim(op, "people", "Rowan", "employer", f"Sample Studio {self.n}",
                                      [{"source_id": source, "revision": revision, "locator": "line 2"}],
                                      self.erev(), approval="proposed")["result"]
        row = self.e.store.read()[1]["claim_proposals"][result["proposal_id"]]
        return self.e.store, "evolution/" + digest([None, op]), row["writer"]

    def bootstrap_domain(self):
        op = self.op()
        self.e.bootstrap_domain(op, f"places{self.n}", OLD, "reviewed fictional contract", self.erev())
        return self.e.store, "evolution/" + digest([None, op]), None

    def addition(self):
        """A fictional domain with an object predicate, and the source an addition to it cites (SETUP)."""
        source, revision = self.source()
        domain = f"shelves{self.n}"
        shelf = {"value_type": "object", "cardinality": "one", "temporal": False, "fields": {"room": "string"},
                 "required": ["room"]}
        with As(SETUP):
            self.e.bootstrap_domain(self.op(), domain, {"predicates": {"shelf": shelf}}, "reviewed fictional contract",
                                    self.erev())
        return domain, [{"source_id": source, "revision": revision, "locator": "line 1"}]

    def add_to_contract(self):
        domain, cited = self.addition()
        op = self.op()
        result = self.e.add_to_contract(op, domain, "shelf", "Shelves keep a label", cited, ["room"], self.erev(),
                                        fields={"label": "string"})["result"]
        row = self.e.store.read()[1]["contract_additions"][result["added"][0]["addition_id"]]
        return self.e.store, "evolution/" + digest([None, op]), row["writer"]

    def review_contract_additions(self):
        domain, cited = self.addition()
        with As(SETUP):
            added = self.e.add_to_contract(self.op(), domain, "shelf", "Shelves keep a label", cited, ["room"],
                                           self.erev(), fields={"label": "string"})["result"]["added"][0]["addition_id"]
            word = owner_word(self.core, "Fixture agent: Keep the shelf label? Fictional owner: Yes.")
        op = self.op()
        self.e.review_contract_additions(op, [{"addition_id": added, "decision": "confirm"}], "The owner said yes",
                                         word["approved_by"], word["approval_sources"], self.erev())
        row = self.e.store.read()[1]["contract_approvals"][f"{domain}@2"]
        return self.e.store, "evolution/" + digest([None, op]), row["writer"]

    # Table row -> the registered tool it exercises.
    OPERATIONS = {"capture_input": "capture_input", "capture_observation": "capture_observation",
                  "record_decision": "record_decision", "record_feedback": "record_feedback",
                  "report_outcome": "report_outcome", "propose_improvement": "propose_improvement",
                  "capture_entity": "capture_entity", "correct_record": "correct_record",
                  "capture_task": "capture_task", "update_task": "update_task", "set_task_status": "set_task_status",
                  "withdraw_record": "withdraw_record", "withdraw_input": "withdraw_input",
                  "capture_claim": "capture_claim", "update_claim": "update_claim", "propose_claim": "capture_claim",
                  "bootstrap_domain": "bootstrap_domain", "add_to_contract": "add_to_contract",
                  "review_contract_additions": "review_contract_additions"}

    def test_every_write_operation_records_its_writer_from_each_identity_source(self):
        for operation in self.OPERATIONS:
            for name, (spec, expected) in SOURCES.items():
                with self.subTest(operation=operation, source=name):
                    with As(spec):
                        store, key, inline = getattr(self, operation)()
                    same_writer(self, store.writer_of(key), expected)
                    if inline is not None:
                        self.assertEqual(inline, store.writer_of(key), "the record and its receipt agree")

    def test_corrections_and_withdrawals_never_inherit_an_earlier_writer(self):
        record = self.note()  # saved as fixture-setup
        op = self.op()
        self.core.correct_record(op, record, "Wording", self.rev(), text="Rowan tidies shelf 3 weekly.")
        row = self.core.store.read()[1]["events"][op]
        self.assertEqual((row["writer"]["agent"], row["writer"]["agent_source"]), ("unknown", "unknown"))
        self.assertNotIn("saved_by", row)
        claim = self.claim()
        source, revision = self.source()
        self.e.update_claim(self.op(), claim, [{"source_id": source, "revision": revision, "locator": "line 2"}],
                            "The note said so", self.erev(), value="Sample Studio")
        versions = self.e.store.read()[1]["claims"][claim]["versions"]
        self.assertEqual([v["writer"]["agent"] for v in versions], ["fixture-setup", "unknown"])

    def test_writer_is_shown_where_provenance_is_read(self):
        source, _ = self.source()
        found = self.core.get_context(source, domain="inputs")["matches"][0]
        self.assertEqual(found["writer"]["agent"], "fixture-setup")
        self.assertEqual(found["writer"]["agent_source"], "server")
        claim = self.claim()
        history = self.e.get_claim_history(claim)
        self.assertEqual(history["versions"][0]["writer"]["agent"], "fixture-setup")

    def test_a_retry_keeps_the_first_writer(self):
        with As(SOURCES["caller_client_info"][0]):
            store, key, _ = self.capture_input()
        first = store.writer_of(key)
        receipt_op = key
        with As(SOURCES["server_oauth"][0]):
            content = f"A fictional fact {receipt_op}."
            self.core.capture_input(operation_id=receipt_op, title="Fictional note", input_type="observation",
                                    content=content, author="Fixture author", captured="2026-12-01", coverage="full",
                                    tags=["fixture"], expected_revision=self.rev())
        self.assertEqual(store.writer_of(key), first)

    def test_malformed_caller_values_are_recorded_as_unknown(self):
        for name, meta in (("x" * 300, None), ("line\nbreak", None), ("fixture", {"gizmo/app": "a" * 500})):
            with self.subTest(name=name[:12]):
                spec = dict(name=name, version=None, meta=meta)
                with As(spec):
                    store, key, _ = self.capture_input()
                found = store.writer_of(key)
                if meta:  # a bad app label is dropped; the client name is still a valid caller value
                    self.assertEqual((found["agent"], found["agent_via"]), ("fixture", "client_info"))
                else:
                    self.assertEqual((found["agent"], found["agent_source"]), ("unknown", "unknown"))

    def test_no_read_tool_shows_its_reader_as_a_writer(self):
        """Writes by one agent, then every read tool the gateway registers, called as another: no result names
        the reader, and no read reaches provenance.current() (which raises outside a write)."""
        import asyncio
        import gateway
        from mcp.server.fastmcp.exceptions import ToolError
        source, revision = self.source()
        claim = self.claim()
        with As(SETUP):
            for operation in self.OPERATIONS:  # every write in the table, so reads have every kind of writer
                getattr(self, operation)()
        reader = "fixture-reader-sweep"
        arguments = {
            "discover": {}, "discover_evolution": {}, "find_input_captures": {}, "get_capture_skill": {},
            "get_backend_identity": {}, "get_upload": {},
            "get_evolution_worker_skill": {}, "identity_questions": {}, "list_claim_repairs": {},
            "list_evolution_work": {}, "list_tasks": {}, "list_work": {},
            "find_tasks": {"query": "shelf"}, "get_context": {"query": "Rowan shelf"},
            "resolve_entity": {"query": "Rowan"}, "get_capture_receipt": {"operation_id": "op-1"},
            "get_claim_history": {"claim_id": claim}, "query_domain": {"domain": "people"},
            "get_evolution_batch": {"domain": "people"}, "get_image_original": {"source_id": source},
            "get_input_passage": {"source_id": source, "revision": revision, "start_line": 1, "end_line": 2},
            "get_evolution_work": {"work_id": "fixture-work", "attempt": 1},
            "get_work_context": {"work_id": "fixture-work", "attempt": 1},
            "get_extraction_coverage": {"work_id": "fixture-work"}}
        servers = [gateway.build_server(self.root, client_label=reader, **profile) for profile in (
            dict(writable=False, can_execute=False), dict(writable=False, can_execute=False, worker_id="w"),
            dict(writable=False, can_execute=False, evolution_worker_id="e", repair_reviewer=True))]
        reads = {name: server for server in reversed(servers) for name, tool in server._tool_manager._tools.items()
                 if tool.annotations and tool.annotations.readOnlyHint}
        self.assertEqual(sorted(set(reads) - set(arguments)), [], "every read tool is called here")
        # get_backend_identity is registered only on a PostgreSQL workspace.
        self.assertEqual(sorted(set(arguments) - set(reads) - {"get_backend_identity"}), [], "a listed read is gone")
        shown = 0
        for name, server in sorted(reads.items()):
            with self.subTest(tool=name):
                try:
                    result = asyncio.run(server._tool_manager.call_tool(name, arguments[name], convert_result=True))
                except ToolError as error:  # a read of a job that doesn't exist; it still must not read a writer
                    result = str(error)
                    self.assertNotIn("read only inside a write", result)
                text = json.dumps(result, default=str)
                self.assertNotIn(reader, text)
                shown += text.count('"writer"')
        self.assertGreater(shown, 0, "reads did show writers, none of them the reader's")

    def test_a_revision_from_another_workspace_is_refused_once_and_not_counted_as_a_conflict(self):
        """The refusal naming another workspace's revision is decided where the store counts the write: one
        attempt and one write_unknown_revision, never a write conflict. A stale revision of this workspace is
        still one conflict."""
        task = self.task()
        foreign = "f" * 40  # a commit ID neither store has published
        with self.assertRaisesRegex(Conflict, "not a revision of this workspace"):
            self.core.set_task_status(self.op(), task, "completed", foreign)
        self.assertEqual(write_counts(lambda: self.core.set_task_status(self.op(), task, "completed", foreign)),
                         {"write_attempts": 1, "write_unknown_revision": 1})
        stale = self.rev()
        with As(SETUP):
            self.core.update_task(self.op(), task, "fixture rename", self.rev(), title="Tidy shelf 4")
        found = write_counts(lambda: self.core.update_task(self.op(), task, "fixture rename", stale, title="Tidy shelf 5"))
        self.assertEqual((found.get("write_attempts"), found.get("write_conflicts"), found.get("write_unknown_revision")),
                         (1, 1, None))

    def test_a_labelled_workspace_still_records_the_writer_and_keeps_the_label_out_of_it(self):
        labelled = Core(self.root, writable=True, label="Work")
        with As(SOURCES["caller_client_info"][0]):
            answer = labelled.capture_input(operation_id="op-labelled", title="Fictional note", input_type="observation",
                                            content="A fictional labelled fact.", author="Fixture author",
                                            captured="2026-12-01", coverage="full", tags=["fixture"],
                                            expected_revision=self.rev())
        self.assertEqual(answer["workspace"], "Work")
        same_writer(self, labelled.store.writer_of("op-labelled"), SOURCES["caller_client_info"][1])
        stored = labelled.store.read()[1]["inputs"][answer["result"]["source_id"]]
        same_writer(self, stored["writer"], SOURCES["caller_client_info"][1])
        self.assertNotIn("Work", json.dumps(stored["writer"]))

    def test_the_writer_is_read_only_inside_a_write(self):
        with As(SOURCES["caller_client_info"][0]):
            with self.assertRaises(provenance.OutsideWrite):
                provenance.current()
            with self.assertRaises(provenance.OutsideWrite):
                provenance.stamp()

    def test_writers_lists_each_write_once_for_counts(self):
        with As(SOURCES["caller_client_info"][0]):
            self.capture_input()
        listed = self.core.store.writers()
        agents = [w["agent"] for w in listed]
        self.assertEqual(agents.count("fixture-desktop 3.1"), 1)
        self.assertEqual(self.core.store.writers(since="2999-01-01T00:00:00Z"), [])


class GitWriterTests(WriterTable, unittest.TestCase):
    make_workspace = staticmethod(git_workspace)


@unittest.skipUnless(os.environ.get("GIZMO_TEST_PG_DSN"), "Dedicated PostgreSQL test database required")
class PostgresWriterTests(WriterTable, unittest.TestCase):
    make_workspace = staticmethod(pg_workspace)


# Mutating tools outside the table. Each publishes only through a store's transact, which records the
# writer with its receipt whatever the tool, so they are covered by the same code the table exercises.
RECEIPT_ONLY = {
    "capture_file", "capture_image", "correct_entity", "confirm_identity", "propose_operation", "execute_operation",
    "enqueue_identity_reconciliation", "apply_identity_results", "correct_claim", "answer_claim_proposal",
    "relabel_claims", "retire_claims", "undo_claim_change", "create_standing_rule", "remove_standing_rule",
    "confirm_standing_rule", "raise_input_trust",
    "update_upload",  # its record also shows why_writer; cancelling changes only the link table
    "nominate_domain", "review_domain_change", "rollback_domain", "request_claim_repair", "rollback_claim_repair",
    "enqueue_evolution_batch", "close_evolution_batch", "enqueue_evolution_work", "requeue_evolution_work",
    "claim_evolution_work", "checkpoint_evolution_work", "submit_evolution_result", "block_evolution_work",
    "claim_work", "checkpoint_work", "submit_result", "report_blocker"}


# Annotated as mutating, but they never publish to the workspace, so there is no write to record a writer on.
# create_upload_link adds a row to the private link table; the upload record, written when a file arrives, names
# the app that made the link (requested_by) beside its own writer.
NO_WORKSPACE_WRITE = {"create_upload_link"}


class MutatingToolCoverageTests(unittest.TestCase):
    """Every mutating tool the gateway registers is either in the table or listed in RECEIPT_ONLY, so a write
    tool added later fails here until someone decides how its writer is shown."""

    def test_every_registered_mutating_tool_is_covered(self):
        import gateway
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = git_workspace(temp.name)
        registered = set()
        for profile in (dict(writable=True, can_execute=True), dict(writable=False, can_execute=False, worker_id="w"),
                        dict(writable=False, can_execute=False, evolution_worker_id="e", repair_reviewer=True)):
            for name, tool in gateway.build_server(root, **profile)._tool_manager._tools.items():
                if not (tool.annotations and tool.annotations.readOnlyHint):
                    registered.add(name)
        tabled = set(WriterTable.OPERATIONS.values())
        self.assertEqual(tabled & RECEIPT_ONLY, set())
        self.assertEqual(sorted(registered - tabled - RECEIPT_ONLY - NO_WORKSPACE_WRITE), [],
                         "a mutating tool has no writer coverage")
        self.assertEqual(sorted((tabled | RECEIPT_ONLY | NO_WORKSPACE_WRITE) - registered), [],
                         "a listed tool is no longer registered")

    def test_a_tool_listed_as_no_workspace_write_publishes_nothing(self):
        import core as core_module
        import uploads
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        core = core_module.Core(git_workspace(temp.name), writable=True)
        uploads.Links(core.store).configure("public_url", "https://uploads.example")
        before = core.store.read()[0]
        self.assertEqual(core.create_upload_link(title="Fictional shelf")["status"], "waiting")
        self.assertEqual(core.store.read()[0], before)

    def test_only_the_stores_publish(self):
        """The writer is recorded in transact; no other module publishes a revision or a receipt."""
        publish = re.compile(r"def transact\(|INSERT INTO gizmo_pg_receipts|\"update-ref\"|'update-ref'")
        found = sorted(path.name for path in RUNTIME.glob("*.py") if publish.search(path.read_text()))
        # evolution.py: EvolutionStore, a Store subclass whose Git call adds Evolution's source guard.
        # workspace_seed.py, seed_replay.py: create or copy a workspace's seed commit, never an operation.
        self.assertEqual(found, ["evolution.py", "postgres_store.py", "seed_replay.py", "store.py", "workspace_seed.py"])


class DerivedTaskWriterTests(unittest.TestCase):
    """A task derived at read time from an older "Pending separate task:" observation was made by no write
    through Gizmo, so its open entry says unknown: never the reader, and never a later change's writer."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(provenance.AGENT_ENV, None)
        self.root = Path(temp.name) / "git-ws"
        observations = self.root / "personal/inventory/observations.json"
        observations.parent.mkdir(parents=True)
        observations.write_text(json.dumps({"schema_version": 1, "records": [
            {"id": "shop-return", "kind": "observation", "raw": "Pending separate task: return brackets to the shop.",
             "status": "pending", "captured_at": "2026-03-04T00:00:00Z", "provenance": ["fixture"]}]}))
        (self.root / ".gizmo-workspace").touch()
        git(self.root, "init", "-q")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "seed")

    def read_as(self, name):
        with As(dict(name=name, version="1")):
            return Core(self.root).list_tasks()["matches"][0]

    def test_a_read_does_not_attribute_the_task_to_the_reader(self):
        for reader in ("fixture-reader-one", "fixture-reader-two"):
            self.assertEqual(self.read_as(reader)["history"][0]["writer"], provenance.unknown())

    def test_a_later_write_does_not_store_its_writer_on_the_earlier_open_entry(self):
        core = Core(self.root, writable=True)
        task = core.list_tasks()["matches"][0]
        with As(dict(name="fixture-finisher", version="1")):
            core.set_task_status("op-finish", task["task_id"], "completed", core.discover()["revision"])
        history = core.store.read()[1]["personal_tasks"][task["task_id"]]["history"]
        self.assertEqual(history[0]["writer"], provenance.unknown())
        self.assertEqual(history[-1]["writer"]["agent"], "fixture-finisher 1")


class WriterCallSiteTests(unittest.TestCase):
    """Every function that reads the current writer runs only inside a store's transact: each is one of a write's
    callbacks or called only from one. A new call site fails here until someone checks that it is."""

    WRITE_ONLY = {
        ("store.py", "transact", "writer"), ("postgres_store.py", "transact", "writer"),
        ("core.py", "_put_input", "stamp"),        # capture_input/capture_file/capture_image apply callbacks
        ("core.py", "_record", "stamp"),           # its nested apply, the record operations' write
        ("core.py", "apply", "stamp"), ("core.py", "apply", "current"),  # nested apply callbacks of writes
        ("core.py", "correct_record", "stamp"), ("core.py", "withdraw_input", "current"),
        ("core.py", "_withdraw_record", "current"),
        ("task_domain.py", "_history", "current"),  # capture/update/set_status; derived rows pass unknown()
        ("evolution.py", "_put_claim", "current"), ("evolution_updates.py", "apply", "current"),
        ("evolution_repair.py", "rollback", "current"), ("standing_rules.py", "create", "current"),
        ("core.py", "raise_input_trust", "current"),  # its nested apply, the raise's write
        ("standing_rules.py", "confirm", "current"),  # confirm_standing_rule's write callback
        ("claim_proposals.py", "propose_update", "current"), ("claim_proposals.py", "propose_capture", "current"),
        ("claim_history.py", "_record", "current"), ("claim_history.py", "relabel", "current"),
        ("claim_history.py", "_split", "current"), ("claim_history.py", "undo", "current"),
        # Upload links: the nested apply callbacks of update_upload's write and of each uploaded file's save.
        ("upload_tools.py", "update_upload", "current"), ("upload_tools.py", "_save_one", "current"),
        ("upload_tools.py", "apply", "current"),
        ("evolution_additions.py", "add", "current"), ("evolution_additions.py", "review", "current")}

    def test_every_writer_read_is_a_known_write_path(self):
        import ast
        found = set()
        for path in RUNTIME.glob("*.py"):
            if path.name == "provenance.py":
                continue
            for function in ast.walk(ast.parse(path.read_text())):
                if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for call in ast.walk(function):
                        if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                                and isinstance(call.func.value, ast.Name) and call.func.value.id == "provenance"
                                and call.func.attr in ("current", "stamp", "writer")):
                            found.add((path.name, function.name, call.func.attr))
        self.assertEqual(sorted(found - self.WRITE_ONLY), [], "a new place reads the writer")
        self.assertEqual(sorted(self.WRITE_ONLY - found), [], "a listed place no longer reads the writer")


class WriterResolutionTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(provenance.AGENT_ENV, None)

    def writer(self, spec):
        with As(spec):
            return {k: v for k, v in provenance.writer().items() if k != "at"}

    def test_server_established_identity_wins_over_caller_stated(self):
        both = dict(name="fixture-desktop", version="3.1", meta={"gizmo/app": "fixture-relay"},
                    configured_agent="fixture-worker")
        self.assertEqual(self.writer(both)["agent"], "fixture-worker")
        os.environ[provenance.AGENT_ENV] = "fixture-service"
        self.assertEqual(self.writer(dict(name="fixture-desktop", version="3.1"))["agent"], "fixture-service")
        self.assertEqual(self.writer(both)["agent"], "fixture-worker", "the profile's own identity comes first")

    def test_an_unusual_oauth_client_id_is_hashed_not_dropped(self):
        found = self.writer(dict(name=None, version=None, oauth_client="client with spaces\nand a newline"))
        self.assertRegex(found["agent"], r"^oauth-client-sha256:[0-9a-f]{16}$")
        self.assertEqual(found["agent_source"], "server")

    def test_a_long_or_unusual_worker_identity_is_hashed_never_replaced_by_the_callers(self):
        """Evolution accepts worker identities up to 200 characters; one past the writer's plain-value limit is
        still the server's, so the caller's relay label or client name never takes its place."""
        for worker in ("w" * 150, "worker with\na newline"):
            found = self.writer(dict(name="fixture-desktop", version="3.1", meta={"gizmo/app": "owner"},
                                     configured_agent=worker))
            self.assertRegex(found["agent"], r"^worker-sha256:[0-9a-f]{16}$")
            self.assertEqual((found["agent_source"], found["agent_via"]), ("server", "server_config"))
        os.environ[provenance.AGENT_ENV] = "s" * 150
        self.assertRegex(self.writer(dict(name="fixture-desktop", version="3.1"))["agent"], r"^worker-sha256:")

    def test_a_forked_connection_gets_its_own_session(self):
        read, write = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.write(write, provenance.connection_id().encode())
            os._exit(0)
        os.waitpid(pid, 0)
        child = os.read(read, 64).decode()
        self.assertNotEqual(child, provenance.connection_id())
        self.assertRegex(child, r"^[0-9a-f]{16}$")


class WriterGrantsNothingTests(unittest.TestCase):
    """A write that claims to be the owner or another agent gains nothing: every approval and permission
    decision comes out the same as for a write with no identity at all."""

    CLAIMS = {"no identity": None,
              "caller says owner": dict(name="owner", version=None, meta={"gizmo/app": "owner", "gizmo/session": "owner"}),
              "server config says owner": dict(name="owner", version=None, configured_agent="owner"),
              "verified client says owner": dict(name="owner", version=None, oauth_client="owner"),
              "claims worker-a": dict(name="worker-a", version=None, meta={"gizmo/app": "worker-a"},
                                      configured_agent="worker-a")}

    rev, op, process, boot = (getattr(test_evolution.EvolutionTests, name) for name in ("rev", "op", "process", "boot"))

    def setUp(self):
        test_evolution.EvolutionTests.setUp(self)

    def refusals(self, attempt):
        seen = {}
        for name, spec in self.CLAIMS.items():
            with As(spec):
                try:
                    attempt()
                    seen[name] = "allowed"
                except Exception as error:  # the refusal's type and message are what must not change
                    seen[name] = (type(error).__name__, str(error))
        return seen

    def assert_same_everywhere(self, seen):
        self.assertEqual(len(set(map(str, seen.values()))), 1, seen)
        self.assertNotEqual(seen["no identity"], "allowed")

    def test_unattended_write_cannot_record_the_owners_approval_whoever_it_claims_to_be(self):
        approval = owner_word(self.core)
        word = approval["approval_sources"][0]["source_id"]
        unattended = Core(self.root, writable=True, unattended=True)
        self.assert_same_everywhere(self.refusals(lambda: unattended.record_decision(
            "op-unattended", "fixture", "Shelf", "Tidy it.", [word], unattended.discover()["revision"],
            approval="explicit", approved_by=approval["approved_by"], approval_sources=[word])))

    def test_an_agent_cannot_lower_an_approved_claim_whoever_it_claims_to_be(self):
        self.boot()
        claim = self.e.capture_claim(self.op(), "people", "Rowan", "employer", "Example Labs", [self.source],
                                     self.rev(), approval="explicit", **owner_word(self.core))["result"]["claim_id"]
        agent = Evolution(self.root, writable=True)
        self.assert_same_everywhere(self.refusals(lambda: agent.update_claim(
            "op-lower", claim, [self.source], "An agent read it differently", self.rev(), value="Sample Studio")))

    def test_another_worker_cannot_submit_a_claimed_job_by_claiming_its_identity(self):
        self.boot()
        self.e.capture_claim(self.op(), "people", "Rowan", "employment", {"organization": "Sample Studio"},
                             [self.source], self.rev())
        job = self.w.list_evolution_work()["eligible"][0]
        attempt = self.w.claim_evolution_work(self.op(), job["work_id"])["result"]["attempt"]
        other = Evolution(self.root, writable=True, worker_id="worker-b", clock=lambda: self.tick[0])
        self.assert_same_everywhere(self.refusals(lambda: other.submit_evolution_result(
            "op-steal", job["work_id"], attempt, {"contract": test_evolution.NEW, "rationale": "Fictional."})))

    def test_no_permission_or_approval_code_reads_the_writer(self):
        """Only the stores (which save and list it) and provenance (which makes it) read a writer back."""
        reads = re.compile(r"""\[['"]writer['"]\]|\.get\(['"]writer['"]|\bwriter_of\(|\.writers\(""")
        allowed = {"provenance.py", "store.py", "postgres_store.py"}
        found = sorted(path.name for path in RUNTIME.glob("*.py")
                       if path.name not in allowed and reads.search(path.read_text()))
        self.assertEqual(found, [])


class WriteConflictCountTests(unittest.TestCase):
    """Write attempts and write conflicts are counted once per write, as counts only."""

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = git_workspace(temp.name)
        self.core = Core(self.root, writable=True)

    counted = staticmethod(write_counts)

    def test_a_stale_write_counts_one_attempt_and_one_conflict_and_a_reused_id_none(self):
        saved = self.core.capture_input(operation_id="op-a", title="Fictional", input_type="observation",
                                        content="Rowan tidies shelf 3.", author="Fixture author",
                                        captured="2026-12-01", coverage="full", tags=["fixture"],
                                        expected_revision=self.core.store.read()[0])
        stale = self.core.store.read()[0]
        task = self.core.capture_task("op-t", saved["result"]["source_id"], saved["revision"], "Tidy", stale,
                                      locator="line 1")["result"]["task_id"]
        self.assertEqual(self.counted(lambda: self.core.set_task_status("op-s", task, "completed", stale)),
                         {"write_attempts": 1, "write_conflicts": 1})
        self.assertEqual(self.counted(lambda: self.core.capture_input(
            operation_id="op-a", title="Fictional", input_type="observation", content="Something else.",
            author="Fixture author", captured="2026-12-01", coverage="full", tags=["fixture"],
            expected_revision=self.core.store.read()[0])), {"write_attempts": 1})


_CHILD = r"""
import json, sys, time
import gizmo_core
sys.path.insert(0, str(gizmo_core.RUNTIME))
import provenance, request_metrics
from core import Core
from store import Conflict
root, agent, task, base, start = sys.argv[1:]
core = Core(root, writable=True)
provenance.CLIENT.set(provenance.connection(None, None, configured_agent=agent))
attempt = request_metrics.Attempt("update_task")
request_metrics.CURRENT.set(attempt)
time.sleep(max(0.0, float(start) - time.time()))
try:
    core.update_task("op-" + agent, task, "fixture rename", base, title="Tidy by " + agent)
    outcome = "ok"
except Conflict:
    outcome = "conflict"
print(json.dumps({"outcome": outcome, "session": provenance.connection_id(),
                  "counts": {k: v for k, v in attempt.counts.items()
                             if k in ("write_attempts", "write_conflicts", "write_conflicts_per_record")}}))
"""


@unittest.skipUnless(os.environ.get("GIZMO_TEST_PG_DSN"), "Dedicated PostgreSQL test database required")
class ConcurrentWritersTests(unittest.TestCase):
    """Two agents, each its own process and so its own session, edit the same task from the same revision."""

    def test_each_write_is_attributed_to_its_own_session_and_the_conflict_is_counted_once(self):
        import time
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = pg_workspace(temp.name)
        core = Core(root, writable=True)
        saved = core.capture_input(operation_id="op-input", title="Fictional", input_type="observation",
                                   content="Rowan tidies shelf 3.", author="Fixture author", captured="2026-12-01",
                                   coverage="full", tags=["fixture"], expected_revision=core.store.read()[0])
        task = core.capture_task("op-task", saved["result"]["source_id"], saved["revision"], "Tidy shelf 3",
                                 core.store.read()[0], locator="line 1")["result"]["task_id"]
        base = core.store.read()[0]
        start = str(time.time() + 3)
        env = {**os.environ}
        env.pop(provenance.AGENT_ENV, None)
        children = {agent: subprocess.Popen([sys.executable, "-I", "-c", _CHILD, str(root), agent, task, base, start],
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
                    for agent in ("fixture-agent-a", "fixture-agent-b")}
        results = {}
        for agent, child in children.items():
            out, err = child.communicate(timeout=120)
            self.assertEqual(child.returncode, 0, err)
            results[agent] = json.loads(out.strip().splitlines()[-1])
        self.assertNotEqual(results["fixture-agent-a"]["session"], results["fixture-agent-b"]["session"])
        winners = [a for a, r in results.items() if r["outcome"] == "ok"]
        losers = [a for a, r in results.items() if r["outcome"] == "conflict"]
        self.assertEqual((len(winners), len(losers)), (1, 1), results)
        winner, loser = winners[0], losers[0]
        stored = core.store.writer_of("op-" + winner)
        self.assertEqual((stored["agent"], stored["agent_source"], stored["session"], stored["session_source"]),
                         (winner, "server", results[winner]["session"], "server"))
        self.assertEqual(core.store.read()[1]["personal_tasks"][task]["history"][-1]["writer"], stored)
        self.assertIsNone(core.store.writer_of("op-" + loser), "a refused write stores no writer")
        self.assertEqual(results[winner]["counts"], {"write_attempts": 1})
        self.assertEqual(results[loser]["counts"],
                         {"write_attempts": 1, "write_conflicts": 1, "write_conflicts_per_record": 1})


class ReportTests(unittest.TestCase):
    """The weekly report's Writes section: counts only, never an agent or session value."""

    def test_report_counts_conflicts_and_distinct_writers_without_their_values(self):
        import gizmo_report
        from datetime import date
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        local = Path(temp.name) / "local"
        workspace = git_workspace(temp.name)
        core = Core(workspace, writable=True)
        for n, spec in enumerate((SOURCES["caller_client_info"][0], SOURCES["server_config"][0],
                                  SOURCES["server_config"][0], None)):
            with As(spec):
                core.capture_input(operation_id=f"op-{n}", title="Fictional", input_type="observation",
                                   content=f"Fact {n}.", author="Fixture author", captured="2026-12-01",
                                   coverage="full", tags=["fixture"], expected_revision=core.store.read()[0])
        folder = local / "runtime" / "profiles" / "write" / "telemetry"
        folder.mkdir(parents=True)
        today = date.today()
        stamp = f"{today.isoformat()}T12:00:00+00:00"
        rows = [{"ts": stamp, "profile": "write", "tool": "update_task", "outcome": "ok",
                 "counts": {"write_attempts": 1}},
                {"ts": stamp, "profile": "write", "tool": "update_task", "outcome": "error",
                 "counts": {"write_attempts": 1, "write_conflicts": 1, "write_conflicts_per_record": 1}},
                {"ts": stamp, "profile": "write", "tool": "capture_input", "outcome": "ok",
                 "counts": {"write_attempts": 2}},
                {"ts": stamp, "profile": "write", "tool": "discover", "outcome": "ok", "counts": {"state_reads": 1}}]
        (folder / "metrics.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        data = gizmo_report.report(local, days=7, today=today, pulls=[], workspace=workspace)
        writes = data["writes"]
        self.assertEqual((writes["attempted"], writes["conflicts"], writes["per_record_conflicts"], writes["conflict_rate"]),
                         (4, 1, 1, 0.25))
        who = writes["writers"]
        self.assertEqual((who["writes"], who["agents"], who["sessions"], who["unknown_agent"], who["unknown_session"]),
                         (4, 2, 1, 1, 0))
        text = gizmo_report.as_text(data)
        self.assertIn("## Writes: 4 attempted, 1 conflicts (rate 0.25)", text)
        rendered = json.dumps(data) + text
        for value in ("fixture-desktop", "fixture-worker", CONNECTION):
            self.assertNotIn(value, rendered)

    def test_an_unreadable_workspace_is_said_so(self):
        import gizmo_report
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        found = gizmo_report.writers(Path(temp.name) / "missing", None)
        self.assertEqual(list(found), ["unread"])
        self.assertRegex(found["unread"], r"^\w+$", "the error type only, never its message")
        text = "\n".join(gizmo_report.writes_text(
            {"attempted": 0, "conflicts": 0, "per_record_conflicts": 0, "conflict_rate": None, "writers": found}))
        self.assertIn(f"wasn't read ({found['unread']})", text)
        self.assertNotIn(temp.name, text)



class LogsAndMetricsTests(unittest.TestCase):
    """Through a real stdio server: the call log and metrics count writes and conflicts, and carry no writer."""

    def test_failed_and_successful_writes_leave_counts_and_no_writer_in_logs_or_metrics(self):
        import asyncio
        import calllog
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.types import Implementation
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = git_workspace(temp.name)
        env = {k: v for k, v in os.environ.items() if k != provenance.AGENT_ENV}
        params = StdioServerParameters(command=sys.executable, env=env,
                                       args=[str(RUNTIME / "gateway.py"), "--workspace", str(root), "--write", "serve"])

        async def scenario():
            async with stdio_client(params) as (r, w), ClientSession(
                    r, w, client_info=Implementation(name="fixture-desktop", version="3.1")) as session:
                await session.initialize()
                stale = (await session.call_tool("discover", {})).structuredContent["revision"]
                arguments = {"operation_id": "op-ok", "title": "Fictional", "input_type": "observation",
                             "content": "Rowan tidies shelf 3.", "coverage": "full", "author": "Fixture author",
                             "captured": "2026-12-06", "tags": ["fixture"], "expected_revision": stale}
                saved = await session.call_tool("capture_input", arguments)
                self.assertFalse(saved.isError, saved.content)
                source = saved.structuredContent["result"]["source_id"]
                task = await session.call_tool("capture_task", {
                    "operation_id": "op-task", "source_id": source, "source_revision": saved.structuredContent["revision"],
                    "title": "Tidy shelf 3", "expected_revision": saved.structuredContent["revision"], "locator": "line 1"})
                self.assertFalse(task.isError, task.content)
                failed = await session.call_tool("set_task_status", {
                    "operation_id": "op-stale", "task_id": task.structuredContent["result"]["task_id"],
                    "status": "completed", "expected_revision": stale})
                self.assertTrue(failed.isError)

        asyncio.run(scenario())
        writer = Core(root).store.writer_of("op-ok")
        self.assertEqual((writer["agent"], writer["agent_source"]), ("fixture-desktop 3.1", "caller"))
        folder = calllog.folder_for(root)
        files = sorted(p for p in folder.rglob("*") if p.is_file())
        self.assertTrue(files)
        text = "\n".join(p.read_text(errors="replace") for p in files)
        self.assertNotIn('"writer"', text)
        self.assertNotIn(writer["session"], text, "the connection's session ID reaches neither logs nor metrics")
        rows = [json.loads(line) for line in (folder / "metrics.jsonl").read_text().splitlines()]
        counts = {row["tool"]: row.get("counts", {}) for row in rows}
        self.assertEqual(counts["capture_input"].get("write_attempts"), 1)
        self.assertEqual((counts["set_task_status"].get("write_attempts"), counts["set_task_status"].get("write_conflicts")),
                         (1, 1))


import test_remote_gateway  # noqa: E402


class RemoteWriterTests(test_remote_gateway.GatewayCase):
    """Over the remote gateway the agent is the OAuth client of the token the server verified; what the caller
    puts in a request's _meta changes nothing, and the stateless HTTP path has no session to record."""

    @test_remote_gateway.served
    async def test_a_remote_write_records_the_verified_client_not_what_the_caller_says(self):
        from test_tool_annotations import capture_args
        revision = (await self.call("discover", {}, "fixture-read-token"))["structuredContent"]["revision"]
        response = await self.rpc("tools/call", {"name": "capture_input",
                                                 "arguments": capture_args(revision, "fixture-remote-writer"),
                                                 "_meta": {"gizmo/app": "owner", "gizmo/session": "owner"}})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["result"].get("isError", False), response.text)
        stored = Core(self.root).store.writer_of("fixture-remote-writer")
        self.assertEqual((stored["agent"], stored["agent_source"], stored["agent_via"]),
                         ("oauth-client:" + test_remote_gateway.CLIENT, "server", "oauth_client"))
        self.assertEqual((stored["session"], stored["session_source"]), ("unknown", "unknown"))


if __name__ == "__main__":
    unittest.main()
