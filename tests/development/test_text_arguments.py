"""Text arguments reach Core as the caller sent them, even when the text happens to be JSON.

The MCP SDK parses a string argument as JSON whenever its annotation is not exactly `str`, so an
optional text field (`str | None`) turned a JSON file sent as text into an object and the call was
refused before Core ran (problems 94d46c1752 and 28582c04dd). All data here is fictional."""
import asyncio
import hashlib
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import gateway

JSON_FILE = '{\n  "name": "Fictional Example",\n  "tags": ["a", "b"],\n  "count": 3\n}\n'


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)


class TextArgumentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "ws"
        self.root.mkdir()
        (self.root / ".gizmo-workspace").touch()
        git(self.root, "init", "-q")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")
        self.server = gateway.build_server(self.root, True, False, client_label="test")

    def call(self, name, arguments):
        return asyncio.run(self.server.call_tool(name, arguments))[1]

    def revision(self):
        return self.call("discover", {})["revision"]

    def test_json_file_sent_as_text_is_kept_verbatim(self):
        for text in (JSON_FILE, '[{"id": 1}, {"id": 2}]', "null", "true"):
            with self.subTest(text=text):
                result = self.call("capture_file", {
                    "operation_id": "op-" + hashlib.sha256(text.encode()).hexdigest()[:12],
                    "expected_revision": self.revision(), "content": text, "filename": "export.json",
                    "title": "null"})["result"]
                # Core hashes the text it received, so a matching hash means the bytes arrived unchanged.
                self.assertEqual(result["content_sha256"], hashlib.sha256(text.encode()).hexdigest())
                self.assertEqual(result["title"], "null")

    def test_lists_sent_as_json_text_are_still_parsed(self):
        result = self.call("capture_file", {
            "operation_id": "op-tags-as-text", "expected_revision": self.revision(), "content": "plain notes\n",
            "filename": "notes.md", "tags": '["file", "fictional"]'})["result"]
        self.assertEqual(result["content_sha256"], hashlib.sha256(b"plain notes\n").hexdigest())

    def test_one_alternative_sent_as_text_becomes_a_list(self):
        base = {"domain": "general", "subject": "shed", "text": "Paint on Saturday",
                "sources": ["external:fictional-1"], "decided_by": "Speaker B"}
        for operation_id, alternatives, expected in (
                ("op-alt-text", "Paint on Sunday", ["Paint on Sunday"]),
                ("op-alt-json", '["Paint on Sunday", "Wait"]', ["Paint on Sunday", "Wait"])):
            with self.subTest(alternatives=alternatives):
                result = self.call("record_decision", {**base, "operation_id": operation_id,
                                                       "expected_revision": self.revision(),
                                                       "alternatives": alternatives})["result"]
                self.assertEqual(result["alternatives"], expected)

    def test_every_tool_keeps_optional_text_as_text(self):
        tools = {tool.name: tool for tool in self.server._tool_manager.list_tools()}
        self.assertIn("content", gateway.text_fields(tools["capture_file"].fn_metadata.arg_model))
        for tool in tools.values():
            textual = gateway.text_fields(tool.fn_metadata.arg_model)
            parsed = tool.fn_metadata.pre_parse_json({name: '{"a": 1}' for name in textual})
            self.assertEqual(parsed, {name: '{"a": 1}' for name in textual}, tool.name)


if __name__ == "__main__":
    unittest.main()
