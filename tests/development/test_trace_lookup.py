"""Trace lookup over fictional Claude Code and Codex traces."""
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import trace_lookup

OP = "op-2026-12-07-fictional1"


class TraceLookupTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.claude = self.root / "claude" / "-Users-fixture-project"
        self.claude.mkdir(parents=True)
        self.codex = self.root / "codex"
        day = self.codex / "sessions" / "2026" / "12" / "07"
        day.mkdir(parents=True)
        lines = [
            {"type": "user", "timestamp": "2026-12-07T10:00:00Z", "message": {"role": "user", "content": "Save my fictional gym."}},
            {"type": "assistant", "timestamp": "2026-12-07T10:00:05Z", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "name": "mcp__gizmo-core__capture_input", "input": {"operation_id": OP, "title": "Gym"}}]}},
        ]
        (self.claude / "11111111-2222-3333-4444-555555555555.jsonl").write_text("\n".join(json.dumps(l) for l in lines) + "\n")
        mention = {"type": "user", "timestamp": "2026-12-07T11:00:00Z", "message": {"role": "user", "content": f"What did {OP} save?"}}
        (self.claude / "99999999-8888-7777-6666-555555555555.jsonl").write_text(json.dumps(mention) + "\n")
        thread = "01a24f7f-f0a8-7562-b361-5d3e9bb91513"
        rollout = [
            {"type": "session_meta", "payload": {"id": thread, "timestamp": "2026-12-07T09:00:00Z", "cwd": "/fixture"}},
            {"type": "response_item", "timestamp": "2026-12-07T09:00:09Z", "payload": {"type": "function_call",
                "name": "mcp__gizmo-core__capture_task", "arguments": json.dumps({"operation_id": OP + "-t1"})}},
        ]
        (day / f"rollout-2026-12-07T09-00-00-{thread}.jsonl").write_text("\n".join(json.dumps(l) for l in rollout) + "\n")
        db = sqlite3.connect(self.codex / "state_5.sqlite")
        db.execute("create table threads (id text, title text, model text, cwd text)")
        db.execute("insert into threads values (?, ?, ?, ?)", (thread, "Fictional errands", "gpt-fixture", "/fixture"))
        db.commit(); db.close()
        self.thread = thread

    def lookup(self, ident):
        return trace_lookup.lookup(ident, str(self.root / "claude"), str(self.codex))

    def test_finds_the_claude_session_that_saved_it_first(self):
        result = self.lookup(OP)
        first = result["conversations"][0]
        self.assertEqual((first["app"], first["role"], first["session"]),
                         ("claude-code", "saved", "11111111-2222-3333-4444-555555555555"))
        self.assertEqual(first["first_message"], "Save my fictional gym.")
        self.assertEqual(result["conversations"][1]["role"], "mentioned")

    def test_finds_the_codex_thread_from_escaped_arguments(self):
        result = self.lookup(OP + "-t1")
        hit = next(h for h in result["conversations"] if h["app"] == "codex")
        self.assertEqual((hit["role"], hit["session"], hit["title"], hit["model"]),
                         ("saved", self.thread, "Fictional errands", "gpt-fixture"))

    def test_unknown_id_finds_nothing_and_bad_ids_are_refused(self):
        self.assertEqual(self.lookup("op-2026-12-07-nothing")["found"], 0)
        with self.assertRaises(ValueError):
            self.lookup("x")


if __name__ == "__main__":
    unittest.main()
