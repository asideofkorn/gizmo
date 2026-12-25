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

    def test_an_answer_is_saved_and_found_with_its_question(self):
        core = Core(self.root, writable=True)
        content = ('Assistant asked: "Does Fictional Cat still get the salmon food?"\n'
                   'User answered: "Yes"')
        saved = core.capture_input(
            operation_id="op-2026-01-01-7f3a91c2", expected_revision=core.discover()["revision"],
            title="Fictional Cat's food", content=content, input_type="observation", author="Fictional User",
            captured="2026-01-01", coverage="full", tags=["pets"], trust="trusted")
        found = core.get_context("salmon", domain="inputs")["matches"]
        self.assertEqual([row["source_id"] for row in found], [saved["result"]["source_id"]])
        self.assertEqual(found[0]["trust"], "trusted")
        self.assertIn(content, found[0]["excerpt"])

    def test_every_client_text_says_to_save_the_question_with_the_answer(self):
        import gateway
        import guidance
        core = Core(self.root, writable=True)
        server = gateway.build_server(self.root, True, False)
        # Clients may cut long instructions short, so the rule sits next to the one about exact words.
        self.assertIn("save the question and the answer together", server.instructions[:1000])
        self.assertIn("ask only for the missing piece", gateway.DESCRIPTIONS["capture_input"])
        skill = core.get_capture_skill()["content"]
        self.assertIn("### An answer to a question", skill)
        self.assertIn("not an approval: ask the full question again", " ".join(skill.split()))
        for task in ("save this exactly", "add that the cat still gets the salmon food",
                     "save that"):
            with self.subTest(task=task):
                self.assertIn(guidance.ANSWER, core.discover(task)["guidance"]["steps"])
        for reader, task in ((core, "what food does the cat get?"), (Core(self.root), "save this exactly")):
            with self.subTest(task=task, writable=reader is core):
                self.assertNotIn(guidance.ANSWER, reader.discover(task)["guidance"]["steps"])


if __name__ == "__main__":
    unittest.main()
