"""Verify the SDK's serialized MCP tool list and existing authorization."""

from contextlib import asynccontextmanager
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

@asynccontextmanager
async def session(root, profile=(), *, reference=False, stderr=None):
    entry = "context" if reference else "gateway"
    command = [sys.executable, "-c", f"from gizmo_core import {entry}; {entry}()",
               "--workspace", str(root), *profile, "serve"]
    params = StdioServerParameters(command=command[0], args=command[1:])
    options = {} if stderr is None else {"errlog": stderr}
    async with stdio_client(params, **options) as streams, ClientSession(*streams) as client:
        await client.initialize()
        yield client


def make_core_workspace(root):
    root.mkdir()
    (root / ".gizmo-workspace").touch()
    for args in (["init", "-q"], ["add", ".gizmo-workspace"],
                 ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "commit", "-qm", "seed"]):
        subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)


def make_reference_workspace(root):
    entry = "from gizmo_core import context; context()"
    subprocess.run([sys.executable, "-c", entry, "--workspace", str(root), "init"],
                   capture_output=True, check=True)


def core_fixture(test):
    temp = TemporaryDirectory()
    test.addCleanup(temp.cleanup)
    root = Path(temp.name) / "workspace"
    stderr = test.enterContext(open(Path(temp.name) / "mcp-stderr", "w"))
    make_core_workspace(root)
    return root, stderr


def capture_args(revision, operation_id="fixture-op-001"):
    return {
        "operation_id": operation_id, "expected_revision": revision, "title": "Fixture note",
        "input_type": "observation", "content": "Fictional observatory opens at 08:00.",
        "coverage": "full", "author": "Fixture", "captured": "2026-12-05", "tags": ["fixture"],
    }


class ToolAnnotationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root, self.stderr = core_fixture(self)

    async def observed_tools(self, profile, *, reference=False, root=None):
        async with session(root or self.root, profile, reference=reference, stderr=self.stderr) as client:
            return {item.name: item.annotations for item in (await client.list_tools()).tools}

    def check_annotations(self, tools, reads, *, additive=(), destructive=()):
        self.assertTrue(tools)
        self.assertTrue(all(hints is not None for hints in tools.values()), tools)
        self.assertEqual({name for name, hints in tools.items() if hints.readOnlyHint}, set(reads))
        for name, hints in tools.items():
            self.assertIs(hints.openWorldHint, False, name)
            if name not in reads:
                self.assertIs(hints.readOnlyHint, False, name)
                # A new upload link on every call; every other mutation takes an operation ID.
                self.assertIs(hints.idempotentHint, name != "create_upload_link", name)
        for name in additive:
            self.assertIs(tools[name].destructiveHint, False, name)
        for name in destructive:
            self.assertIs(tools[name].destructiveHint, True, name)

    async def test_core_read_write_execute_wire_profiles_and_revision_guards(self):
        read_names = {
            "discover", "get_context", "list_tasks", "find_tasks", "resolve_entity", "identity_questions",
            "get_capture_receipt", "find_input_captures", "get_image_original", "get_input_passage",
            "get_capture_skill", "discover_evolution", "query_domain", "get_evolution_worker_skill", "list_claim_repairs",
            "get_evolution_batch", "get_extraction_coverage", "get_claim_history", "get_upload",
        }
        read = await self.observed_tools(())
        self.check_annotations(read, read_names)
        self.assertNotIn("capture_input", read)
        write = await self.observed_tools(("--write",))
        self.check_annotations(write, read_names, additive=("capture_input", "capture_image", "capture_task",
                                                            "create_upload_link"),
                               destructive=("withdraw_input", "withdraw_record", "nominate_domain",
                                             "add_to_contract", "review_contract_additions"))
        self.assertNotIn("execute_operation", write)
        self.assertNotIn("review_domain_change", write)
        self.assertNotIn("close_evolution_batch", write)
        self.assertIn("enqueue_evolution_batch", write)
        execute = await self.observed_tools(("--write", "--execute"))
        self.check_annotations(execute, read_names,
                               destructive=("execute_operation", "rollback_domain", "close_evolution_batch",
                                            "review_domain_change", "nominate_domain"))

        async with session(self.root, stderr=self.stderr) as client:
            discovery = await client.call_tool("discover", {})
            self.assertFalse(discovery.isError, discovery.content)
            initial_revision = discovery.structuredContent["revision"]
            readonly = await client.call_tool("capture_input", capture_args(initial_revision))
            self.assertTrue(readonly.isError)

        async with session(self.root, ("--write",), stderr=self.stderr) as client:
            arguments = capture_args(initial_revision)
            first = await client.call_tool("capture_input", arguments)
            replay = await client.call_tool("capture_input", arguments)
            stale = await client.call_tool("capture_input", capture_args(initial_revision, "fixture-op-002"))
            self.assertFalse(first.isError, first.content)
            self.assertFalse(replay.isError, replay.content)
            self.assertEqual(first.structuredContent, replay.structuredContent)
            # A new capture only adds a record, so a stale revision is applied to the current state.
            self.assertFalse(stale.isError, stale.content)
            # Changing an existing record still requires the current revision.
            withdrawal = await client.call_tool("withdraw_input", {
                "operation_id": "fixture-op-003", "source_id": first.structuredContent["result"]["source_id"],
                "reason": "fixture", "expected_revision": initial_revision})
            self.assertTrue(withdrawal.isError)
            self.assertIn("revision", str(withdrawal.content).lower())

    async def test_worker_wire_profiles_keep_context_readonly_and_mutations_scoped(self):
        worker = await self.observed_tools(("--worker-id", "fixture-worker"))
        self.check_annotations(worker, {"list_work", "get_work_context"}, destructive=("checkpoint_work",))
        self.assertNotIn("capture_input", worker)
        for scenario in (("--evolution-worker-id", "fixture-proposer"),
                         ("--evolution-worker-id", "fixture-reviewer", "--repair-reviewer")):
            with self.subTest(scenario=scenario):
                worker = await self.observed_tools(scenario)
                self.check_annotations(worker, {"list_evolution_work", "get_evolution_work",
                                                "get_evolution_worker_skill"},
                                       destructive=("submit_evolution_result",))
                self.assertNotIn("review_domain_change", worker)
                self.assertNotIn("capture_input", worker)

    async def test_reference_wire_profiles_keep_lease_reads_scoped(self):
        reference_root = self.root.parent / "reference"
        make_reference_workspace(reference_root)
        read_names = {"discover", "get_context", "list_refresh"}
        reader = await self.observed_tools((), reference=True, root=reference_root)
        self.check_annotations(reader, read_names)
        self.assertNotIn("save_finding", reader)
        self.assertNotIn("review_refresh", reader)
        profile = ("--worker-id", "fixture-worker", "--write")
        writer = await self.observed_tools(profile, reference=True, root=reference_root)
        self.check_annotations(writer, read_names | {"get_refresh", "review_refresh"},
                               additive=("register_source",), destructive=("save_finding", "record_check"))
        async with session(reference_root, profile, reference=True, stderr=self.stderr) as client:
            response = await client.call_tool("get_refresh", {"work_id": "missing", "attempt": 1})
            self.assertTrue(response.isError)
            self.assertIn("claim", str(response.content).lower())
