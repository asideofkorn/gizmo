"""Failed calls through the MCP server are kept as problems: message and Core frames, never arguments."""
import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest

import gizmo_core

import calllog
import fixtures
import request_metrics

HERE = Path(gizmo_core.RUNTIME)


def problems(folder, wait=5.0):
    deadline = time.monotonic() + wait
    while True:
        rows = [json.loads(line) for path in sorted(Path(folder).glob("problems-*.jsonl"))
                for line in path.read_text().splitlines()]
        if rows or time.monotonic() > deadline:
            return rows
        time.sleep(0.05)


class ProblemCaptureTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Problems")

    def serve(self, calls):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.types import Implementation
        params = StdioServerParameters(command=sys.executable,
                                       args=[str(HERE / "gateway.py"), "--workspace", str(self.root), "--write", "serve"])
        results = []

        async def scenario():
            async with stdio_client(params) as (r, w), ClientSession(
                    r, w, client_info=Implementation(name="fictional-app", version="1.0")) as session:
                await session.initialize()
                for name, arguments in calls:
                    results.append(await session.call_tool(name, arguments))
        asyncio.run(scenario())
        return results

    def test_failed_call_keeps_message_and_core_frames_but_not_arguments(self):
        secret_body = "Fictional note body that must not be logged"
        results = self.serve([
            ("discover", {}),
            ("correct_record", {"operation_id": "op-problem-1", "record_id": "record-fictional",
                                "expected_revision": "not-a-revision", "reason": secret_body, "changes": {}}),
        ])
        self.assertFalse(results[0].isError)
        self.assertTrue(results[1].isError)
        rows = problems(calllog.folder_for(self.root))
        self.assertEqual([r["tool"] for r in rows], ["correct_record"], "only the failed call is a problem")
        row = rows[0]
        self.assertEqual(row["outcome"], "error")
        self.assertEqual(row["error_category"], "ValueError")
        self.assertIn("Supply at least one field", row["message"])
        self.assertRegex(row["frames"][-1], r"^core\.py:\d+ correct_record$")
        self.assertEqual(row["saved_by"], "fictional-app 1.0")
        self.assertIn("core_build", row)
        self.assertNotIn(secret_body, json.dumps(row))
        self.assertNotIn("arguments", row)

    def test_unknown_tool_is_an_invalid_request_problem(self):
        self.serve([("no_such_tool", {})])
        rows = problems(calllog.folder_for(self.root))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["error_category"], "invalid_request")
        self.assertEqual(rows[0]["frames"], [])

    def test_validation_errors_do_not_echo_the_input(self):
        secret_body = "Fictional note body that must not be logged"
        self.serve([("capture_input", {"operation_id": "op-problem-2", "content": secret_body})])
        rows = problems(calllog.folder_for(self.root))
        self.assertEqual(rows[0]["error_category"], "invalid_request")
        self.assertIn("Field required", rows[0]["message"])
        self.assertNotIn("Fictional note", rows[0]["message"])
        self.assertNotIn("op-problem-2", rows[0]["message"])
        self.assertNotIn("pydantic.dev", rows[0]["message"])

    def test_message_is_scrubbed_and_bounded(self):
        attempt = request_metrics.Attempt("get_context")
        attempt.error = "ValueError"
        row = request_metrics.problem_row(attempt, "error",
                                          "bad key sk-" + "a" * 30 + "\n\n" + "x " * 600)
        self.assertNotIn("sk-aaaa", row["message"])
        self.assertLessEqual(len(row["message"]), request_metrics.MAX_PROBLEM_MESSAGE)
        self.assertNotIn("\n", row["message"])

    def test_old_problem_months_are_pruned(self):
        with TemporaryDirectory() as folder:
            for month in ("2026-01", "2026-08", "2026-09", "2026-12"):
                (Path(folder) / f"problems-{month}.jsonl").write_text("{}\n")
            (Path(folder) / "calls-2026-01.jsonl").write_text("{}\n")
            calllog.prune(folder, today="2026-12-09", prefix="problems-")
            left = sorted(p.name for p in Path(folder).iterdir())
            self.assertEqual(left, ["calls-2026-01.jsonl", "problems-2026-09.jsonl", "problems-2026-12.jsonl"])


if __name__ == "__main__":
    unittest.main()
