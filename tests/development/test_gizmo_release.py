"""Release preparation on a copy of the version files, with a fictional changelog."""
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

import gizmo_release

REPOSITORY = Path(__file__).resolve().parents[2]
CHANGELOG = """# Changelog

Intro text.

## Unreleased

- **Newer entry.** Fictional.
  - **Upgrade note:** none.

## 3.1.0

Prepared, not yet published: no tag exists for it yet.
When it is published, add the date here.

- **Older entry.** Fictional.

## 3.0.0 (2020-01-02)

- First.
"""


@unittest.skipUnless((REPOSITORY / "pyproject.toml").is_file(), "needs the source checkout")
class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        runtime = self.root / "src" / "gizmo_core" / "runtime"
        runtime.mkdir(parents=True)
        shutil.copy(REPOSITORY / "pyproject.toml", self.root)
        for name in ("VERSION", "BUILD.json"):
            shutil.copy(REPOSITORY / "src" / "gizmo_core" / "runtime" / name, runtime)
        (self.root / "README.md").write_text("# Gizmo\n\n**Status:** `3.0.0`, pre-release. More text.\n")
        (self.root / "CHANGELOG.md").write_text(CHANGELOG)

    def changelog(self):
        return (self.root / "CHANGELOG.md").read_text()

    def test_prepare_dates_a_prepared_section_and_puts_newer_entries_first(self):
        self.assertEqual(gizmo_release.prepare("3.1.0", "2026-02-03", self.root), [])
        text = self.changelog()
        self.assertIn("## Unreleased\n\n## 3.1.0 (2026-02-03)\n\n- **Newer entry.** Fictional.\n"
                      "  - **Upgrade note:** none.\n\n- **Older entry.** Fictional.\n\n## 3.0.0 (2020-01-02)", text)
        self.assertNotIn("not yet published", text)
        self.assertTrue(text.startswith("# Changelog\n\nIntro text.\n\n## Unreleased\n"))
        self.assertEqual(set(gizmo_release.versions(self.root).values()), {"3.1.0"})
        self.assertIn("**Status:** `3.1.0`, pre-release.", (self.root / "README.md").read_text())
        stamp = json.loads((self.root / "src/gizmo_core/runtime/BUILD.json").read_text())
        self.assertEqual((stamp["version"], stamp["source_commit"]), ("3.1.0", None))

    def test_prepare_makes_a_new_section_for_a_new_version(self):
        gizmo_release.prepare("3.2.0", "2026-02-03", self.root)
        self.assertIn("## Unreleased\n\n## 3.2.0 (2026-02-03)\n\n- **Newer entry.** Fictional.\n"
                      "  - **Upgrade note:** none.\n\n## 3.1.0\n\nPrepared, not yet published", self.changelog())

    def test_prepare_refuses_what_it_cannot_release(self):
        before = self.changelog()
        for version, date, reason in (("3.0.0", "2026-02-03", "was released"), ("three", "2026-02-03", "not a version"),
                                      ("3.2.0", "next week", "not a date")):
            with self.assertRaises(gizmo_release.ReleaseError) as raised:
                gizmo_release.prepare(version, date, self.root)
            self.assertIn(reason, str(raised.exception))
        gizmo_release.prepare("3.2.0", "2026-02-03", self.root)
        with self.assertRaises(gizmo_release.ReleaseError) as raised:
            gizmo_release.prepare("3.3.0", "2026-02-04", self.root)
        self.assertIn("nothing to release", str(raised.exception))
        self.assertNotEqual(before, self.changelog())

    def test_check_names_everything_still_open_then_passes(self):
        version, problems = gizmo_release.check(root=self.root)
        self.assertEqual(len(problems), 3, problems)  # entries under Unreleased, no dated section, no notes
        gizmo_release.prepare("3.1.0", "2026-02-03", self.root)
        notes = self.root / "docs" / "releases" / "3.1.0.md"
        notes.parent.mkdir(parents=True)
        notes.write_text("# Gizmo 3.1.0 (draft release notes)\n\nText.\n")
        self.assertEqual(gizmo_release.check(root=self.root),
                         ("3.1.0", ["docs/releases/3.1.0.md is still marked as a draft in its first lines."]))
        notes.write_text("# Gizmo 3.1.0\n\nText.\n")
        self.assertEqual(gizmo_release.check("v3.1.0", self.root), ("3.1.0", []))
        self.assertIn("must be v3.1.0", gizmo_release.check("v3.1.1", self.root)[1][0])
        (self.root / "src/gizmo_core/runtime/VERSION").write_text("3.0.9\n")
        self.assertIn("disagree", gizmo_release.check(root=self.root)[1][0])


if __name__ == "__main__":
    unittest.main()
