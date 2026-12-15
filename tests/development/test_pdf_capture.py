"""PDFs kept as original bytes through capture_file, with optional agent-supplied text (fictional data only)."""
import base64
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import gizmo_core
from test_tool_annotations import make_core_workspace

core_module = gizmo_core.load("core")
image_capture = gizmo_core.load("image_capture")
gizmo_relay = gizmo_core.load("gizmo_relay")
gateway = gizmo_core.load("gateway")

PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
TEXT = "Chapter 4\nFictional reading on jobs to be done.\nCustomers hire products to make progress."


def inline(raw):
    return base64.b64encode(raw).decode("ascii")


class PdfCaptureTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.root = folder / "workspace"
        self.allowed = folder / "allowed"
        self.allowed.mkdir()
        make_core_workspace(self.root)
        self.core = core_module.Core(self.root, writable=True, file_roots=[self.allowed])

    def rev(self):
        return self.core.discover()["revision"]

    def test_inline_pdf_with_text_is_kept_searchable_and_returned_verified(self):
        saved = self.core.capture_file("op-pdf-1", self.rev(), data_base64=inline(PDF), content=TEXT,
                                       filename="chapter-4.pdf", title="Fictional course chapter 4",
                                       media_note="Text read from the PDF by the agent",
                                       sensitivity="sensitive")["result"]
        self.assertEqual((saved["capture_kind"], saved["format"]), ("original_media", "pdf"))
        self.assertEqual(saved["original_integrity"], "verified")
        self.assertEqual(saved["original_file"]["mime_type"], "application/pdf")
        self.assertEqual(saved["pdf_text"], "supplied with the file")
        self.assertEqual(saved["tags"], ["file", "pdf"])
        source = saved["source_id"]
        back = self.core.get_image_original(source)
        self.assertEqual(base64.b64decode(back["data_base64"]), PDF)
        self.assertEqual(back["original_integrity"], "verified")
        self.assertIn("original_file", back)
        match, = [m for m in self.core.get_context("hire products progress", "inputs")["matches"]
                  if m["source_id"] == source]
        passage = self.core.get_input_passage(source, match["expansion"]["revision"], 2, 2)
        self.assertIn("jobs to be done", str(passage))

    def test_local_pdf_without_text_is_found_by_title_and_says_what_is_missing(self):
        path = self.allowed / "Chapter 4.pdf"
        path.write_bytes(PDF)
        saved = self.core.capture_file("op-pdf-2", self.rev(), path=str(path))["result"]
        self.assertEqual(saved["filename"], "Chapter 4.pdf")
        self.assertEqual(saved["pdf_text"], "not saved")
        self.assertIn("doesn't read PDF text", saved["next_step"])
        self.assertNotIn(str(self.allowed), str(saved))
        found = self.core.get_context("Chapter 4", "inputs")["matches"]
        self.assertIn(saved["source_id"], [m["source_id"] for m in found])
        again = self.core.capture_file("op-pdf-3", self.rev(), data_base64=inline(PDF))["result"]
        self.assertEqual(again["same_content_as"], [saved["source_id"]])

    def test_blank_text_is_reported_as_not_saved(self):
        for index, blank in enumerate(("", " \n\t ")):
            with self.subTest(repr(blank)):
                saved = self.core.capture_file(f"op-blank-{index}", self.rev(), data_base64=inline(PDF),
                                               content=blank)["result"]
                self.assertEqual(saved["pdf_text"], "not saved")
                self.assertIn("doesn't read PDF text", saved["next_step"])

    def test_tool_description_reads_as_whole_sentences(self):
        description = gateway.DESCRIPTIONS["capture_file"]
        self.assertNotIn("Core and", description)
        self.assertIn("Core decides what to do with a file: each contact card", description)

    def test_refuses_what_is_not_a_whole_pdf(self):
        cases = (({"data_base64": inline(b"just some text")}, "PDF header"),
                 ({"data_base64": inline(PDF[:-7])}, "incomplete"),
                 ({"data_base64": "not base64!"}, "standard base64"),
                 ({"data_base64": inline(PDF), "path": str(self.allowed / "x.pdf")}, "not both"))
        for index, (arguments, message) in enumerate(cases):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                self.core.capture_file(f"op-bad-{index}", self.rev(), **arguments)
        outside = self.root.parent / "outside.pdf"
        outside.write_bytes(PDF)
        with self.assertRaises(PermissionError):
            self.core.capture_file("op-outside", self.rev(), path=str(outside))

    def test_withdrawal_erases_the_original(self):
        saved = self.core.capture_file("op-pdf-4", self.rev(), data_base64=inline(PDF))["result"]
        stored = image_capture.Originals(self.core.store).root / saved["source_id"]
        self.assertTrue(stored.exists())
        self.core.withdraw_input("op-withdraw", saved["source_id"], "fixture: user asked", self.rev())
        self.assertFalse(stored.exists())
        with self.assertRaises(ValueError):
            self.core.get_image_original(saved["source_id"])

    def test_relay_sends_a_pdf_path_as_bytes_and_text_as_content(self):
        pdf = self.allowed / "reading.PDF"
        pdf.write_bytes(PDF)
        args = gizmo_relay.resolve_paths("capture_file", {"path": str(pdf)})
        self.assertNotIn("path", args)
        self.assertEqual(base64.b64decode(args["data_base64"]), PDF)
        self.assertEqual(args["filename"], "reading.PDF")
        notes = self.allowed / "notes.md"
        notes.write_text("Fictional notes.")
        self.assertEqual(gizmo_relay.resolve_paths("capture_file", {"path": str(notes)})["content"],
                         "Fictional notes.")


if __name__ == "__main__":
    unittest.main()
