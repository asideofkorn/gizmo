"""Linking a corrected or enriched capture to an earlier input with version_of_source_id. Synthetic fixtures."""
import base64
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
import zlib

from core import Core
import fixtures

URL = "https://fixture.example.invalid/notes"


def note(operation_id, revision, content, **extra):
    return dict(operation_id=operation_id, expected_revision=revision, title="Fictional meeting notes",
                input_type="observation", content=content, coverage="full", author="Fixture author",
                captured="2026-01-01", tags=["fixture"], **extra)


class CaptureVersionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Capture versions")
        self.core = Core(self.root, writable=True)

    def test_input_without_url_can_be_corrected_with_a_linked_version(self):
        first = self.core.capture_input(**note("op-first", self.core.discover()["revision"], "Draft notes."))
        fixed = self.core.capture_input(**note("op-fixed", first["revision"], "Corrected notes.",
                                               version_of_source_id=first["result"]["source_id"]))
        self.assertEqual(fixed["result"]["version_of_source_id"], first["result"]["source_id"])

    def test_refusals_say_which_link_rule_failed(self):
        first = self.core.capture_input(**note("op-first", self.core.discover()["revision"], "Draft notes.",
                                               source_url=URL))
        source_id, revision = first["result"]["source_id"], first["revision"]
        with self.assertRaisesRegex(ValueError, "no current input"):
            self.core.capture_input(**note("op-missing", revision, "Other notes.", source_url=URL,
                                           version_of_source_id="input-fictional"))
        with self.assertRaisesRegex(ValueError, "same source_url as the earlier input"):
            self.core.capture_input(**note("op-no-url", revision, "Corrected notes.", version_of_source_id=source_id))
        with self.assertRaisesRegex(ValueError, "same source_url as the earlier input"):
            self.core.capture_input(**note("op-other-url", revision, "Corrected notes.", version_of_source_id=source_id,
                                           source_url="https://fixture.example.invalid/other"))
        linked = self.core.capture_input(**note("op-linked", revision, "Corrected notes.", source_url=URL,
                                                version_of_source_id=source_id))
        self.assertEqual(linked["result"]["version_of_source_id"], source_id)

    def image(self, operation_id, revision, pixel, **extra):
        return self.core.capture_image(operation_id=operation_id, expected_revision=revision, mime_type="image/png",
                                       data_base64=base64.b64encode(png(pixel)).decode(), **extra)

    def test_image_without_url_can_be_replaced_with_a_linked_version(self):
        first = self.image("op-image-first", self.core.discover()["revision"], b"\x00\x00\x00")
        fixed = self.image("op-image-fixed", first["revision"], b"\xff\xff\xff",
                           version_of_source_id=first["result"]["source_id"])
        self.assertEqual(fixed["result"]["version_of_source_id"], first["result"]["source_id"])

    def test_image_refusals_say_which_link_rule_failed(self):
        first = self.image("op-image-first", self.core.discover()["revision"], b"\x00\x00\x00", source_url=URL)
        source_id, revision = first["result"]["source_id"], first["revision"]
        with self.assertRaisesRegex(ValueError, "no current input"):
            self.image("op-image-missing", revision, b"\xff\xff\xff", source_url=URL,
                       version_of_source_id="input-fictional")
        with self.assertRaisesRegex(ValueError, "same source_url as the earlier input"):
            self.image("op-image-no-url", revision, b"\xff\xff\xff", version_of_source_id=source_id)
        with self.assertRaisesRegex(ValueError, "same source_url as the earlier input"):
            self.image("op-image-other-url", revision, b"\xff\xff\xff", version_of_source_id=source_id,
                       source_url="https://fixture.example.invalid/other")
        linked = self.image("op-image-linked", revision, b"\xff\xff\xff", source_url=URL,
                            version_of_source_id=source_id)
        self.assertEqual(linked["result"]["version_of_source_id"], source_id)


def png(pixel):
    """A 1x1 RGB PNG of one pixel colour."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00" + pixel)) + chunk(b"IEND", b""))


if __name__ == "__main__":
    unittest.main()
