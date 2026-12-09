"""Install project instructions without replacing the user's existing rules."""
import tempfile
import unittest
from pathlib import Path

from client_guidance import install


class GuidanceInstallTests(unittest.TestCase):
    def test_both_clients_get_the_same_instruction_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            existing = b"# Project rules\r\nKeep receipts.\r\n"
            (project / "AGENTS.md").write_bytes(existing)
            install(project)
            first = (project / "AGENTS.md").read_bytes()
            install(project)
            self.assertEqual(first, (project / "AGENTS.md").read_bytes())
            self.assertTrue(first.startswith(existing))
            for name in ("AGENTS.md", "CLAUDE.md"):
                rules = (project / name).read_text()
                self.assertEqual(rules.count("<!-- gizmo-core:begin -->"), 1)
                self.assertIn("discover", rules)
                self.assertIn("planning", rules)
                self.assertIn("list_tasks", rules)
                self.assertIn("selected Gizmo workspace", rules)

    def test_linked_rules_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            original = project / "shared.md"
            original.write_text("Shared rules")
            (project / "CLAUDE.md").symlink_to(original)
            with self.assertRaises(ValueError):
                install(project)
            self.assertFalse((project / "AGENTS.md").exists())
            self.assertEqual(original.read_text(), "Shared rules")
