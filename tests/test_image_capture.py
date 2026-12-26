"""Original images use workspace-scoped metadata and a private, durable sidecar."""

import base64
import hashlib
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zlib

from PIL import Image

import gizmo_core
from test_tool_annotations import make_core_workspace


core_module = gizmo_core.load("core")
image_capture = gizmo_core.load("image_capture")


def fixture_image(image_format="PNG", size=(2, 3), **kwargs):
    with BytesIO() as encoded:
        Image.new("RGB", size, color=(40, 60, 100)).save(encoded, format=image_format, **kwargs)
        return encoded.getvalue()


def sized_png(size):
    raw = fixture_image()
    # A private ancillary chunk fills the exact remaining space without
    # changing decoded pixels or relying on tolerated trailing bytes.
    payload = b"x" * (size - len(raw) - 12)
    chunk = b"giZm" + payload
    crc = zlib.crc32(chunk).to_bytes(4, "big")
    return raw[:-12] + len(payload).to_bytes(4, "big") + chunk + crc + raw[-12:]


def inline(raw):
    return base64.b64encode(raw).decode("ascii")


class OriginalImageTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.root = self.folder / "workspace"
        self.allowed = self.folder / "allowed"
        self.allowed.mkdir()
        make_core_workspace(self.root)
        self.core = core_module.Core(self.root, writable=True, file_roots=[self.allowed])
        self.raw = fixture_image()

    def args(self, operation_id, **values):
        return {"operation_id": operation_id, "expected_revision": self.core.discover()["revision"],
                "mime_type": "image/png", "data_base64": inline(self.raw),
                "source_url": "https://fixtures.example/blue-image", "source_revision": "fixture-r1",
                "captured": "2026-12-05", "author": "Fictional archive", "sensitivity": "sensitive",
                **values}

    def test_capture_date_keeps_an_offset_timestamp_with_a_date_only_path(self):
        saved = self.core.capture_image(**self.args("fixture-stamp", captured="2026-12-05T09:30:00+01:00"))["result"]
        self.assertEqual(saved["captured"], "2026-12-05T09:30:00+01:00")
        path = self.core.get_context(saved["source_id"], "inputs")["matches"][0]["path"]
        self.assertTrue(path.startswith("inputs/2026-12-05-"), path)
        with self.assertRaisesRegex(ValueError, "timezone offset"):
            self.core.capture_image(**self.args("fixture-naive", captured="2026-12-05T09:30:00"))

    def test_local_and_inline_read_back_originals_after_restart_and_backup(self):
        # A misleading suffix has no effect when the decoded signature matches
        # the declared type.
        file = self.allowed / "fixture.jpg"
        file.write_bytes(self.raw)
        local = self.args("fixture-image-local", path=str(file), data_base64=None)
        receipt = self.core.capture_image(**local)
        result = receipt["result"]
        media = result["original_image"]
        self.assertEqual(result["filename"], "fixture.jpg")
        self.assertEqual(media["mime_type"], "image/png")
        self.assertEqual(media["sha256"], hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(result["source_revision"], "fixture-r1")
        self.assertEqual(result["capture_kind"], "original_media")
        self.assertEqual(result["original_integrity"], "verified")

        remote = core_module.Core(self.root, writable=True)
        jpg = fixture_image("JPEG", progressive=True)
        index = remote.capture_image(**self.args(
            "fixture-image-inline", mime_type="image/jpeg", data_base64=inline(jpg)))
        with BytesIO() as encoded:
            first, second = (Image.new("RGB", (2, 3), color) for color in ("red", "blue"))
            first.save(encoded, format="GIF", save_all=True, append_images=[second])
            animated = encoded.getvalue()
        moving = remote.capture_image(**self.args(
            "fixture-image-gif", mime_type="image/gif", data_base64=inline(animated)))
        self.assertEqual(moving["result"]["original_image"]["frames"], 2)
        reader = core_module.Core(self.root)
        for capture, raw in ((receipt, self.raw), (index, jpg), (moving, animated)):
            source = capture["result"]["source_id"]
            self.assertEqual(reader.get_image_original(source)["data_base64"], inline(raw))
            self.assertEqual(reader.get_capture_receipt(capture["operation_id"], "original_media")["status"],
                             "captured")
            git_object = subprocess.run(["git", "-C", str(self.root), "hash-object", "--stdin"], input=raw,
                                        capture_output=True, check=True).stdout.decode().strip()
            self.assertNotEqual(subprocess.run(["git", "-C", str(self.root), "cat-file", "-e", git_object],
                                               capture_output=True).returncode, 0)
            self.assertNotIn(inline(raw), str(capture))
        backup = self.folder / "restore"
        shutil.copytree(self.root, backup)
        restored = core_module.Core(backup)
        source = receipt["result"]["source_id"]
        self.assertEqual(restored.get_image_original(source)["data_base64"], inline(self.raw))
        other = self.folder / "other-workspace"
        make_core_workspace(other)
        with self.assertRaisesRegex(ValueError, "this workspace"):
            core_module.Core(other).get_image_original(source)

        observation = self.core.capture_observation(
            "fixture-image-ocr", "inputs", "Fictional image", "Fixture OCR text.", [source],
            self.core.discover()["revision"])
        self.assertNotEqual(observation["result"]["source_id"], source)
        self.assertEqual(reader.get_image_original(source)["data_base64"], inline(self.raw))

    def test_malformed_content_scope_and_size_limits(self):
        jpeg = fixture_image("JPEG")
        cases = [
            {"data_base64": "not base64!"},
            {"data_base64": inline(b"\x89PNG\r\n\x1a\nother content")},
            {"data_base64": inline(self.raw[:-1])},
            {"data_base64": inline(self.raw[:-13] + bytes([self.raw[-13] ^ 1]) + self.raw[-12:])},
            {"data_base64": inline(jpeg[:-2]), "mime_type": "image/jpeg"},
            {"data_base64": inline(jpeg + b"unframed data\xff\xd9"), "mime_type": "image/jpeg"},
            {"data_base64": inline(jpeg)},
            {"data_base64": inline(fixture_image(size=(image_capture.MAX_DIMENSION + 1, 1)))},
            {"mime_type": "image/gif"},
        ]
        for number, case in enumerate(cases, 1):
            with self.subTest(case=number), self.assertRaises(ValueError):
                self.core.capture_image(**self.args(f"fixture-bad-{number}", **case))
        outside = self.folder / "outside.png"
        outside.write_bytes(self.raw)
        denied = self.allowed / "link.png"
        denied.symlink_to(outside)
        for path in (outside, denied):
            with self.assertRaises(PermissionError):
                self.core.capture_image(**self.args("fixture-outside", path=str(path), data_base64=None))
        file = self.allowed / "valid.png"
        for size in (image_capture.MAX_BYTES - 1, image_capture.MAX_BYTES, image_capture.MAX_BYTES + 1):
            raw = sized_png(size)
            file.write_bytes(raw)
            values = [
                self.args(f"fixture-size-inline-{size}", data_base64=inline(raw)),
                self.args(f"fixture-size-local-{size}", path=str(file), data_base64=None),
            ]
            for arguments in values:
                with self.subTest(size=size, operation=arguments["operation_id"]):
                    if size > image_capture.MAX_BYTES:
                        with self.assertRaisesRegex(ValueError, str(image_capture.MAX_BYTES)):
                            self.core.capture_image(**arguments)
                    else:
                        # The prior call in this loop may have advanced the shared revision.
                        arguments["expected_revision"] = self.core.discover()["revision"]
                        receipt = self.core.capture_image(**arguments)
                        self.assertEqual(receipt["result"]["original_image"]["size_bytes"], size)
        with self.assertRaisesRegex(PermissionError, "can't read local paths.*create_upload_link.*same machine"):
            core_module.Core(self.root, writable=True).capture_image(
                **self.args("fixture-no-local-profile", path=str(file), data_base64=None))
        with self.assertRaises(PermissionError):
            core_module.Core(self.root).capture_image(**self.args("fixture-read-only"))

    def test_reconcile_interrupted_publication_and_withdrawal(self):
        args = self.args("fixture-interrupted")
        before = args["expected_revision"]
        vault = image_capture.Originals(self.core.store)
        transact = self.core.store.transact

        def interrupt_before_commit(_operation, _payload, _expected, apply):
            # Stands in for transact up to publication, so it sets the write's writer as transact does.
            import provenance
            token = provenance.WRITE.set(provenance.writer())
            try:
                revision, state = self.core.store.read()
                apply(state, revision)
            finally:
                provenance.WRITE.reset(token)
            raise InterruptedError("synthetic interruption before Git publication")

        with patch.object(self.core.store, "transact", side_effect=interrupt_before_commit):
            with self.assertRaises(InterruptedError):
                self.core.capture_image(**args)
        orphan = next(vault.root.glob("input-*"))
        self.assertEqual(orphan.read_bytes(), self.raw)
        (vault.root / ".incoming-interrupted").write_bytes(self.raw[:8])
        self.assertEqual(self.core.get_capture_receipt(args["operation_id"])["status"], "not_found")
        with self.assertRaisesRegex(ValueError, "active original image"):
            self.core.get_image_original(orphan.name)
        self.assertEqual(self.core.discover()["revision"], before)

        def interrupt_after_commit(operation, payload, expected, apply):
            transact(operation, payload, expected, apply)
            raise InterruptedError("synthetic lost acknowledgment after publication")

        with patch.object(self.core.store, "transact", side_effect=interrupt_after_commit):
            with self.assertRaises(InterruptedError):
                self.core.capture_image(**args)
        self.assertEqual(list(vault.root.glob(".incoming-*")), [])
        restarted = core_module.Core(self.root, writable=True)
        recovered = restarted.get_capture_receipt(args["operation_id"], "original_media")
        self.assertEqual(recovered["status"], "captured")
        self.assertTrue(recovered["receipt"]["result"]["satisfies_requested_capture"])
        replay = restarted.capture_image(**args)
        source = replay["result"]["source_id"]
        self.assertEqual(source, orphan.name)
        self.assertEqual(list(vault.root.glob("input-*")), [orphan])
        self.assertEqual(recovered["receipt"]["revision"], replay["revision"])

        orphan.write_bytes(b"corrupt")
        absent = restarted.get_capture_receipt(args["operation_id"], "original_media")
        self.assertEqual(absent["status"], "original_unavailable")
        self.assertFalse(absent["receipt"]["result"]["satisfies_requested_capture"])
        with self.assertRaises(image_capture.OriginalUnavailable):
            restarted.get_image_original(source)

        withdrawal = ("fixture-withdraw", source, "Fictional withdrawal", replay["revision"])
        with patch.object(image_capture.Originals, "erase", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                restarted.withdraw_input(*withdrawal)
        self.assertTrue(orphan.exists())
        with self.assertRaisesRegex(ValueError, "active original image"):
            restarted.get_image_original(source)
        restarted.withdraw_input(*withdrawal)
        self.assertFalse(orphan.exists())
        final = restarted.capture_image(**args)
        self.assertEqual(final["result"]["status"], "withdrawn")
        self.assertFalse(orphan.exists())

    def test_purge_fails_closed_until_interrupted_sidecar_erasure_succeeds(self):
        result = self.core.capture_image(**self.args("fixture-purge-image"))
        source = result["result"]["source_id"]
        path = image_capture.Originals(self.core.store).root / source
        with patch.object(image_capture.Originals, "erase", side_effect=PermissionError("fixture erase failure")):
            with self.assertRaises(PermissionError):
                self.core.withdraw_input("fixture-purge-withdraw", source, "Withdraw fixture bytes",
                                         result["revision"])
            revision = self.core.discover()["revision"]
            with self.assertRaises(PermissionError):
                self.core.store.purge_withdrawn()
            self.assertEqual(self.core.discover()["revision"], revision)
            self.assertTrue(path.exists())
        receipt = self.core.get_capture_receipt("fixture-purge-image")
        self.assertEqual(receipt["status"], "withdrawn")
        report = self.core.store.purge_withdrawn()
        self.assertTrue(report["verified_absent"])
        self.assertFalse(path.exists())
