"""Core serves its capture skill over MCP, so clients without a checkout can read it."""
import hashlib
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from core import Core
import capture_skill

REPO = Path(__file__).resolve().parents[1]


class CaptureSkillTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / ".gizmo-workspace").touch()
        for args in [("init", "-q"), ("add", "."),
                     ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Seed")]:
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

    def test_served_skill_is_the_repository_skill_and_read_only(self):
        source = (REPO / "skills/capture/SKILL.md").read_text()
        # The packaged copy is what installed Core serves; it must not drift from the repository file.
        self.assertEqual((REPO / "src/gizmo_core/runtime/skills/capture/SKILL.md").read_text(), source)
        skill = Core(self.root).get_capture_skill()
        self.assertEqual(skill["content"], source)
        self.assertEqual(skill["sha256"], hashlib.sha256(source.encode()).hexdigest())
        self.assertEqual((skill["name"], skill["capability"]), ("capture", "guidance_only"))
        self.assertTrue(skill["content"].startswith("---\nname: capture\n"))
        self.assertEqual(Core(self.root).get_capture_skill(skill["sha256"])["sha256"], skill["sha256"])
        with self.assertRaisesRegex(ValueError, "differs"):
            capture_skill.get_skill("0" * 64)


if __name__ == "__main__":
    unittest.main()
