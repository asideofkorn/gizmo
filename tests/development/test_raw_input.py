"""Exercise verbatim capture, discoverability and replay on a disposable workspace."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from core import Core


class RawInputTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / ".gizmo-workspace").touch()
        def git(*args):
            subprocess.run(["git", "-C", self.root, *args], capture_output=True, check=True)
        git("init", "-q")
        git("add", ".gizmo-workspace")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "seed")
        self.core = Core(self.root, writable=True)
        self.args = dict(operation_id="reader/chose-a-key", title='Harbor: "trial"\n---',
                         input_type="recipe", coverage="user_description", author="fictional chef",
                         captured="2026-11-30", tags=["test", "cooking"], source_url="https://example.test/harbor",
                         content="  \r\nCrème fraîche\t½ cup.\r\n---\n  ", expected_revision=self.core.discover()["revision"])

    def test_verbatim_and_frontmatter_and_replay(self):
        receipt = self.core.capture_input(**self.args)
        row = receipt["result"]
        self.assertIn("inputs", Core(self.root).discover()["domains"])
        raw = self.core.store.read()[1].read_bytes(row["path"])
        self.assertTrue(row["path"].startswith("inputs/2026-11-30-"))
        self.assertEqual(row["path"].count("/"), 1)
        header, sep, body = raw.removeprefix(b"---\n").partition(b"\n---\n")
        self.assertEqual(body, self.args["content"].encode("utf-8"))
        self.assertIn(b'"https://example.test/harbor"', header)
        self.assertEqual(receipt, self.core.capture_input(**self.args))
        with self.assertRaises(ValueError):
            self.core.capture_input(**{**self.args, "content": "changed"})
        self.core.capture_observation("annotation", "trial", "interpretation",
                                      "Possibly a metric measure.", [row["source_id"]], receipt["revision"])
        self.assertEqual(self.core.store.read()[1].read_bytes(row["path"]), raw)
        fresh = Core(self.root)
        exact = fresh.get_context(row["source_id"], "inputs")["matches"][0]
        self.assertEqual(exact["content"], self.args["content"])
        self.assertEqual(exact["revision"], receipt["revision"])
        self.assertEqual(exact["coverage"], "user_description")
        self.assertEqual(exact["role"], "raw-input")
        candidate = fresh.get_context("crème", "inputs")["matches"][0]
        self.assertEqual(candidate["source_id"], row["source_id"])
        self.assertIn("excerpt", candidate)
        self.assertNotIn("content", candidate)
        self.assertEqual(fresh.get_context("not-present", "inputs")["matches"], [])
        self.assertEqual(fresh.get_context("crème", "other")["matches"], [])

    def test_invalid_capture_and_read_only_never_publish(self):
        with self.assertRaises(PermissionError):
            Core(self.root).capture_input(**self.args)
        for change in ({"coverage": "assumed"}, {"captured": "../bad"}, {"tags": [None]},
                       {"content": " "}, {"input_type": "not-an-input"}):
            with self.assertRaises(ValueError):
                self.core.capture_input(**{**self.args, **change})
        self.assertEqual(self.core.discover()["revision"], self.args["expected_revision"])
