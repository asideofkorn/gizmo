"""What made-up photos say about themselves: read from their bytes, kept apart, never failing a save."""
import base64
import json
import unittest

import gizmo_core
from test_upload_links import DEVICE_MAKE, DEVICE_MODEL, PDF, UploadCase, exif_block, heic, jpeg, png

file_metadata = gizmo_core.load("file_metadata")
image_capture = gizmo_core.load("image_capture")


def read(raw, mime="image/jpeg", name=None):
    return file_metadata.read(raw, mime, name)


class ReadTests(unittest.TestCase):
    def test_date_position_and_device_are_read(self):
        found = read(jpeg(exif_block(software="FictOS 4.1")), name="IMG_0042.jpg")
        self.assertEqual(found["taken"], "2026-11-02T14:05:09+02:00")
        self.assertEqual(found["utc_offset"], "+02:00")
        self.assertEqual(found["position"], {"latitude": -33.865, "longitude": -70.65, "accuracy_m": 8.0})
        self.assertEqual(found["device"], {"make": DEVICE_MAKE, "model": DEVICE_MODEL})
        self.assertEqual(found["software"], "FictOS 4.1")
        self.assertIn("not proof", found["note"])

    def test_a_date_without_an_offset_says_so(self):
        found = read(jpeg(exif_block(offset=None)))
        self.assertEqual((found["taken"], found["utc_offset"]), ("2026-11-02T14:05:09", "not recorded"))

    def test_heic_metadata_is_read_through_its_exif_item(self):
        found = read(heic(exif_block()), "image/heic")
        self.assertEqual(found["taken"], "2026-11-02T14:05:09+02:00")
        self.assertEqual(found["device"]["model"], DEVICE_MODEL)
        image_capture.inspect(heic(exif_block()), "image/heic")  # still a structurally valid HEIC

    def test_each_origin_hint_with_its_evidence(self):
        cases = [
            (jpeg(exif_block()), "image/jpeg", "IMG_0042.jpg", "camera", "camera make or model recorded"),
            (jpeg(exif_block(device=False, exposure=False, gps=False, comment="Screenshot")), "image/jpeg", "a.jpg",
             "screenshot", "screenshot marker in the file's metadata"),
            (png(), "image/png", "Screenshot 2026-12-01 at 10.00.00.png", "screenshot", "file name says screenshot"),
            (jpeg(), "image/jpeg", "IMG-20261201-WA0007.jpg", "received_or_saved",
             "file name follows a messaging app's pattern"),
            (jpeg(), "image/jpeg", "photo.jpg", "received_or_saved", "no camera fields at all"),
            (png(), "image/png", "drawing.png", "unknown", "no camera fields at all"),
            (jpeg(exif_block(device=False, exposure=False, gps=False)), "image/jpeg", "x.jpg", "unknown",
             "metadata present but no camera fields"),
        ]
        for raw, mime, name, value, evidence in cases:
            with self.subTest(name=name, value=value):
                hint = read(raw, mime, name)["origin_hint"]
                self.assertEqual(hint["value"], value)
                self.assertIn(evidence, hint["evidence"])
                self.assertIn("guess", hint["note"])

    def test_an_image_without_metadata_has_none(self):
        found = read(png(), "image/png")
        for key in ("taken", "position", "device", "software"):
            self.assertNotIn(key, found)

    def test_malformed_metadata_is_left_out(self):
        good = jpeg(exif_block())
        start = good.index(b"Exif\x00\x00") + 6
        broken = good[:start] + b"MM\x00\x2a\xff\xff\xff\xf0" + good[start + 8:]  # IFD offset past the end
        found = read(broken)
        for key in ("taken", "position", "device"):
            self.assertNotIn(key, found)
        bad_gps = read(jpeg(exif_block(gps=False)) + b"")
        self.assertNotIn("position", bad_gps)
        self.assertEqual(read(heic(b"Exif\x00\x00garbage"), "image/heic")["origin_hint"]["value"], "received_or_saved")

    def test_pdfs_keep_no_document_information(self):
        self.assertEqual(file_metadata.read(PDF, "application/pdf"), {})


class SavedMetadataTests(UploadCase):
    def test_metadata_is_kept_with_the_input_and_capture_image_matches(self):
        raw = jpeg(exif_block())
        made, secret = self.link()
        self.request(secret, [("IMG_0042.jpg", "image/jpeg", raw)])
        record = self.core.get_upload(made["upload_id"])
        entry = record["files"][0]
        self.assertEqual(entry["date_and_location"], {"taken": True, "position": True})
        via_link = self.core.get_context(entry["source_id"], "inputs")["matches"][0]["file_metadata"]
        direct = self.core.capture_image("op-direct-1", self.core.discover()["revision"], "image/jpeg",
                                         data_base64=base64.b64encode(raw).decode(),
                                         filename="IMG_0042.jpg")["result"]["file_metadata"]
        self.assertEqual(via_link, direct)
        self.assertEqual(via_link["position"]["latitude"], -33.865)

    def test_a_malformed_photo_header_still_saves(self):
        good = jpeg(exif_block())
        start = good.index(b"Exif\x00\x00") + 6
        broken = good[:start] + b"MM\x00\x2a\xff\xff\xff\xf0" + good[start + 8:]
        made, secret = self.link()
        self.request(secret, [("x.jpg", "image/jpeg", broken)])
        entry = self.core.get_upload(made["upload_id"])["files"][0]
        self.assertEqual((entry["result"], entry["date_and_location"]), ("saved", {"taken": False, "position": False}))

    def test_search_says_a_position_exists_but_leaves_coordinates_to_an_exact_read(self):
        made, secret = self.link(title="Fictional trailhead sign")
        self.request(secret, [("IMG_0042.jpg", "image/jpeg", jpeg(exif_block()))])
        found = self.core.get_context("trailhead sign", "inputs")["matches"][0]
        self.assertEqual(found["file_metadata"]["position"]["present"], True)
        self.assertNotIn("-33.865", json.dumps(found))
        by_upload = self.core.get_context(made["upload_id"])
        self.assertNotIn("-33.865", json.dumps(by_upload))
        exact = self.core.get_context(found["source_id"], "inputs")["matches"][0]
        self.assertEqual(exact["file_metadata"]["position"]["longitude"], -70.65)

    def test_the_person_can_correct_the_origin_and_say_who_sent_it(self):
        made, secret = self.link()
        self.request(secret, [("IMG_0042.jpg", "image/jpeg", jpeg(exif_block()))])
        self.core.update_upload("op-origin-1", made["upload_id"],
                                files=[{"position": 1, "origin": "received_or_saved", "came_from": "a fictional neighbour"}])
        entry = self.core.get_upload(made["upload_id"])["files"][0]
        self.assertEqual(entry["person_says"], {"origin": "received_or_saved", "came_from": "a fictional neighbour"})
        row = self.core.get_context(entry["source_id"], "inputs")["matches"][0]
        self.assertEqual(row["file_metadata"]["origin_hint"]["value"], "camera")  # what the file says stays apart
        self.assertEqual(row["person_says"]["origin"], "received_or_saved")


if __name__ == "__main__":
    unittest.main()
