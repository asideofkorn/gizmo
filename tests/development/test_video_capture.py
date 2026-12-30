"""MP4 and MOV files kept as original bytes through capture_file. Every video is synthetic: built here, box by box."""
import base64
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest

import gizmo_core
from test_tool_annotations import make_core_workspace

core_module = gizmo_core.load("core")
file_origins = gizmo_core.load("file_origins")
gateway = gizmo_core.load("gateway")
gizmo_relay = gizmo_core.load("gizmo_relay")
image_capture = gizmo_core.load("image_capture")
upload_tools = gizmo_core.load("upload_tools")
video_capture = gizmo_core.load("video_capture")

UPRIGHT = (0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
QUARTER_TURN = (0, 0x10000, 0, -0x10000, 0, 0, 0, 0, 0x40000000)
TRANSCRIPT = "Fictional demo\nThe narrator tightens the blue widget.\nThen the lamp turns on."


def box(kind, payload=b"", large=False):
    if large:
        return struct.pack(">I4sQ", 1, kind, len(payload) + 16) + payload
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def ftyp(brand=b"isom", *compatible):
    return box(b"ftyp", brand + b"\0\0\2\0" + b"".join(compatible or (brand,)))


def mvhd(scale=1000, duration=2500, version=0):
    times = struct.pack(">QQIQ" if version else ">IIII", 0, 0, scale, duration)
    return box(b"mvhd", bytes([version, 0, 0, 0]) + times + bytes(80))


def tkhd(width=640, height=360, matrix=UPRIGHT, version=0):
    head = struct.pack(">QQIIQ" if version else ">IIIII", 0, 0, 1, 0, 0)
    return box(b"tkhd", bytes([version, 0, 0, 1]) + head + bytes(16) + struct.pack(">9i", *matrix)
               + struct.pack(">II", width << 16, height << 16))


def trak(handler=b"vide", header=None):
    return box(b"trak", (tkhd() if header is None else header)
               + box(b"mdia", box(b"hdlr", bytes(8) + handler + bytes(13))))


def video(brand=b"isom", moov=None, mdat=b"fictional media"):
    return ftyp(brand) + box(b"moov", mvhd() + trak() if moov is None else moov) + box(b"mdat", mdat)


MP4, MOV = video(), video(b"qt  ")


def inline(raw):
    return base64.b64encode(raw).decode("ascii")


class ContainerTests(unittest.TestCase):
    def test_reads_what_the_container_declares(self):
        size = {"width": 640, "height": 360}
        cases = {
            "mp4": (MP4, {"mime_type": "video/mp4", "duration_seconds": 2.5, **size}),
            "mov": (MOV, {"mime_type": "video/quicktime", "duration_seconds": 2.5, **size}),
            "version 1 headers": (video(moov=mvhd(600, 900, 1) + trak(header=tkhd(version=1))),
                                  {"mime_type": "video/mp4", "duration_seconds": 1.5, **size}),
            "phone held upright": (video(moov=mvhd() + trak(header=tkhd(matrix=QUARTER_TURN))),
                                   {"mime_type": "video/mp4", "duration_seconds": 2.5, "width": 360, "height": 640}),
            "sound track first": (video(moov=mvhd() + trak(b"soun", tkhd(0, 0)) + trak()),
                                  {"mime_type": "video/mp4", "duration_seconds": 2.5, **size}),
            "64-bit media box": (ftyp() + box(b"mdat", b"x", large=True) + box(b"moov", mvhd() + trak()),
                                 {"mime_type": "video/mp4", "duration_seconds": 2.5, **size}),
        }
        for name, (raw, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(video_capture.inspect(raw), expected)

    def test_unreadable_values_are_left_out_not_guessed(self):
        size = {"width": 640, "height": 360}
        duration = {"duration_seconds": 2.5}
        cases = {
            "zero time scale": (mvhd(scale=0) + trak(), size),
            "zero duration": (mvhd(duration=0) + trak(), size),
            "unknown duration": (mvhd(duration=2 ** 32 - 1) + trak(), size),
            "unknown long duration": (mvhd(duration=2 ** 64 - 1, version=1) + trak(), size),
            "absurd duration": (mvhd(1, 2 ** 63, 1) + trak(), size),
            "unknown header version": (box(b"mvhd", b"\7" + bytes(99)) + trak(), size),
            "short movie header": (box(b"mvhd", bytes(6)) + trak(), size),
            "short track header": (mvhd() + trak(header=box(b"tkhd", bytes(20))), duration),
            "no picture size": (mvhd() + trak(header=tkhd(0, 0)), duration),
            "track without a handler": (mvhd() + box(b"trak", tkhd()), duration),
            "overrunning track": (mvhd() + box(b"trak", struct.pack(">I4s", 2 ** 31, b"tkhd")), duration),
            "overrunning child": (mvhd() + struct.pack(">I4s", 2 ** 31, b"trak"), {}),
            "compressed movie box": (box(b"cmov", bytes(40)), {}),
        }
        for name, (moov, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(video_capture.inspect(video(moov=moov)), {"mime_type": "video/mp4", **expected})

    def test_refuses_broken_or_hostile_containers(self):
        movie = box(b"moov", mvhd() + trak())
        cases = {
            "cut short": MP4[:-3],
            "bytes after the last box": MP4 + b"\1\2\3",
            "size smaller than its header": MP4 + struct.pack(">I4s", 4, b"free"),
            "64-bit size past the end": MP4 + struct.pack(">I4sQ", 1, b"free", 2 ** 64 - 1),
            "64-bit size cut short": MP4 + struct.pack(">I4s", 1, b"free"),
            "no movie box": ftyp() + box(b"mdat", b"x"),
            "no media data": ftyp() + movie,
            "empty media data": ftyp() + movie + box(b"mdat"),
            "two movie boxes": ftyp() + movie + movie + box(b"mdat", b"x"),
            "too many boxes": MP4 + box(b"free") * (video_capture.MAX_BOXES + 1),
        }
        for name, raw in cases.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "incomplete or malformed"):
                video_capture.inspect(raw)

    def test_every_truncation_is_refused_cleanly(self):
        for end in range(len(MP4)):
            with self.subTest(end), self.assertRaises(ValueError):
                video_capture.inspect(MP4[:end])

    def test_refuses_images_and_audio_in_the_same_container(self):
        for brand in (b"heic", b"mif1", b"msf1", b"avif", b"M4A ", b"zzzz", b""):
            raw = box(b"ftyp", brand and brand + bytes(4) + b"isommp42") + MP4[len(ftyp()):]
            with self.subTest(brand), self.assertRaisesRegex(ValueError, "neither"):
                video_capture.inspect(raw)
        with self.assertRaisesRegex(ValueError, "no video track"):
            video_capture.inspect(video(moov=mvhd() + trak(b"soun", tkhd(0, 0))))


class VideoCaptureTests(unittest.TestCase):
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

    def save(self, operation_id, raw=MP4, **arguments):
        return self.core.capture_file(operation_id, self.rev(), data_base64=inline(raw), **arguments)["result"]

    def test_both_formats_by_path_and_inline_come_back_unchanged(self):
        for suffix, raw, mime in ((".mp4", MP4, "video/mp4"), (".MOV", MOV, "video/quicktime")):
            path = self.allowed / f"Demo{suffix}"
            path.write_bytes(raw)
            for way, arguments in (("path", {"path": str(path)}),
                                   ("inline", {"data_base64": inline(raw), "filename": path.name})):
                with self.subTest(suffix=suffix, way=way):
                    saved = self.core.capture_file(f"op-{suffix[1:]}-{way}", self.rev(), **arguments)["result"]
                    self.assertEqual((saved["capture_kind"], saved["format"]),
                                     ("original_media", suffix[1:].lower()))
                    self.assertEqual(saved["original_integrity"], "verified")
                    self.assertEqual((saved["tags"], saved["filename"]), (["file", "video"], path.name))
                    original = saved["original_file"]
                    self.assertEqual((original["mime_type"], original["size_bytes"]), (mime, len(raw)))
                    self.assertEqual((original["duration_seconds"], original["width"], original["height"]),
                                     (2.5, 640, 360))
                    self.assertNotIn(str(self.allowed), str(saved))
                    back = self.core.get_image_original(saved["source_id"])
                    self.assertEqual(base64.b64decode(back["data_base64"]), raw)
                    self.assertEqual(back["original_file"], original)

    def test_a_reader_can_tell_it_is_a_video_nobody_watched(self):
        saved = self.save("op-plain", title="Fictional widget demo")
        self.assertIn("has not watched", saved["next_step"])
        self.assertNotIn("PDF", saved["next_step"])
        search, = self.core.get_context("widget demo", "inputs")["matches"]
        exact, = self.core.get_context(saved["source_id"], "inputs")["matches"]
        for shown in (saved, search, exact):
            self.assertIs(shown["watched_by_gizmo"], False)
            self.assertEqual((shown["video_text"], shown["format"]), ("not saved", "mp4"))
            self.assertNotIn("pdf_text", shown)
            self.assertNotIn("expansion", shown)

    def test_a_transcript_is_searchable_beside_the_original(self):
        saved = self.save("op-text", content=TRANSCRIPT, media_note="Automatic transcript")
        self.assertEqual((saved["video_text"], saved["watched_by_gizmo"]), ("supplied with the file", False))
        match, = self.core.get_context("narrator tightens widget", "inputs")["matches"]
        passage = self.core.get_input_passage(saved["source_id"], match["expansion"]["revision"], 2, 2)
        self.assertEqual(passage["content"], TRANSCRIPT.splitlines()[1])
        self.assertEqual(self.save("op-blank", content=" \n")["video_text"], "not saved")

    def test_source_details_duplicates_receipt_and_retry(self):
        details = {"source_url": "https://video.example/demo", "source_ref": "example:demo-1",
                   "author": "fictional.author (Example)", "captured": "2026-01-02", "media_note": "Fictional clip",
                   "trust": "semi_trusted"}
        revision = self.rev()
        first = self.core.capture_file("op-first", revision, data_base64=inline(MP4), **details)["result"]
        for name, value in details.items():
            self.assertEqual(first["source-url" if name == "source_url" else name], value)
        retry = self.core.capture_file("op-first", revision, data_base64=inline(MP4), **details)["result"]
        self.assertEqual(retry["source_id"], first["source_id"])
        again = self.save("op-again", source_ref="example:demo-1")
        self.assertEqual(again["same_content_as"], [first["source_id"]])
        self.assertEqual(again["same_source_ref_as"], [first["source_id"]])
        found = self.core.find_input_captures(source_url=details["source_url"])
        self.assertIn(first["source_id"], str(found))
        path = self.allowed / "copy.mp4"
        path.write_bytes(MP4)
        self.assertEqual(self.core.find_input_captures(paths=[str(path)])["already_saved"], 1)
        receipt = self.core.get_capture_receipt("op-first")
        self.assertIn(first["original_file"]["sha256"], str(receipt))
        self.assertIn("verified", str(receipt))

    def test_withdrawal_erases_the_original(self):
        saved = self.save("op-gone", content=TRANSCRIPT)
        stored = image_capture.Originals(self.core.store).root / saved["source_id"]
        self.assertEqual(stored.read_bytes(), MP4)
        done = self.core.withdraw_input("op-withdraw", saved["source_id"], "fixture: user asked", self.rev())["result"]
        self.assertEqual((done["status"], done["capture_kind"]), ("withdrawn", "original_media"))
        self.assertFalse(stored.exists())
        with self.assertRaises(ValueError):
            self.core.get_image_original(saved["source_id"])
        receipt = str(self.core.get_capture_receipt("op-gone"))
        self.assertIn("withdrawn", receipt)
        self.assertNotIn("watched_by_gizmo", receipt)

    def test_refuses_files_that_are_not_what_they_say(self):
        pdf = b"%PDF-1.4\ntrailer\n%%EOF\n"
        cases = ((b"just some text", "clip.mp4", "ftyp"), (MP4[:-5], "clip.mp4", "incomplete or malformed"),
                 (MP4, "clip.mov", "extension"), (MOV, "clip.mp4", "extension"), (MP4, "paper.pdf", "extension"),
                 (pdf, "clip.mp4", "extension"), (b"just some text", None, "PDF header"))
        for index, (raw, name, message) in enumerate(cases):
            with self.subTest(name=name, message=message), self.assertRaisesRegex(ValueError, message):
                self.save(f"op-bad-{index}", raw, filename=name)
        path = self.allowed / "clip.mov"
        path.write_bytes(MP4)
        with self.assertRaisesRegex(ValueError, "extension"):
            self.core.capture_file("op-bad-path", self.rev(), path=str(path), filename="Fictional clip")
        with self.assertRaisesRegex(ValueError, "not both"):
            self.core.capture_file("op-both", self.rev(), path=str(path), data_base64=inline(MP4))
        originals = image_capture.Originals(self.core.store).root
        self.assertEqual([p for p in originals.glob("input-*")] if originals.exists() else [], [])

    def test_refuses_a_file_over_the_limit(self):
        raw = video(mdat=bytes(image_capture.MAX_BYTES))
        path = self.allowed / "long.mp4"
        path.write_bytes(raw)
        for index, arguments in enumerate(({"path": str(path)}, {"data_base64": inline(raw)})):
            with self.subTest(index), self.assertRaisesRegex(ValueError, "20 MiB"):
                self.core.capture_file(f"op-long-{index}", self.rev(), **arguments)

    def test_paths_keep_their_boundaries(self):
        outside = self.root.parent / "outside.mp4"
        outside.write_bytes(MP4)
        with self.assertRaisesRegex(PermissionError, "Send the video as data_base64"):
            self.core.capture_file("op-outside", self.rev(), path=str(outside))
        remote = core_module.Core(self.root, writable=True)
        with self.assertRaisesRegex(PermissionError, "upload links don't take video"):
            remote.capture_file("op-remote", self.rev(), path=str(outside))

    def test_image_capture_and_upload_links_still_refuse_video(self):
        for raw in (MP4, MOV):
            for mime in ("image/heic", "image/heif", "image/png", "image/gif", "video/mp4", "video/quicktime"):
                with self.subTest(mime=mime), self.assertRaises(ValueError):
                    self.core.capture_image("op-image", self.rev(), mime, data_base64=inline(raw))
            self.assertIsNone(upload_tools.sniff(raw))
        self.assertFalse([t for t in upload_tools.ACCEPTS["types"] if t.startswith("video/")])

    def test_relay_sends_a_video_as_bytes_and_writes_one_back(self):
        for name, raw, mime in (("demo.MP4", MP4, "video/mp4"), ("demo.mov", MOV, "video/quicktime")):
            with self.subTest(name):
                path = self.allowed / name
                path.write_bytes(raw)
                sent = gizmo_relay.resolve_paths("capture_file", {"path": str(path)})
                self.assertEqual((base64.b64decode(sent["data_base64"]), sent["filename"]), (raw, name))
                self.assertNotIn("path", sent)
                result = gizmo_relay.save_image_locally({"structuredContent": {
                    "source_id": "input-fictional-video", "original_file": {"mime_type": mime},
                    "data_base64": inline(raw)}})
                written = Path(result["structuredContent"]["saved_to"])
                self.addCleanup(written.unlink, missing_ok=True)
                self.assertEqual((written.suffix, written.read_bytes()),
                                 (".mov" if raw is MOV else ".mp4", raw))
        self.assertEqual(set(gizmo_relay.BYTE_FILES), set(gizmo_core.load("document_capture").EXTENSIONS))

    def test_file_origin_backfill_finds_videos(self):
        path = self.allowed / "demo.mov"
        path.write_bytes(MOV)
        self.assertEqual([p.name for paths in file_origins.scan([self.allowed]).values() for p in paths], ["demo.mov"])

    def test_tool_description_says_core_does_not_watch(self):
        description = gateway.DESCRIPTIONS["capture_file"]
        self.assertIn("MP4 or MOV video", description)
        self.assertIn("has not watched or listened", description)


if __name__ == "__main__":
    unittest.main()
