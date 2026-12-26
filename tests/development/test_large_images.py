"""Whole phone photos: 20 MiB originals, HEIC/HEIF, and the relay handing files over (fictional data only)."""
import asyncio
import base64
import io
import json
import os
from pathlib import Path
import random
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

import gizmo_core

from PIL import Image

import gizmo_relay
import image_capture
import fixtures

HERE = Path(gizmo_core.RUNTIME)


def box(kind, payload=b""):
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def heif(width=4032, height=3024, brand=b"heic", extra=b""):
    ispe = box(b"ispe", b"\0\0\0\0" + width.to_bytes(4, "big") + height.to_bytes(4, "big"))
    meta = box(b"meta", b"\0\0\0\0" + box(b"iprp", box(b"ipco", ispe)))
    return box(b"ftyp", brand + b"\0\0\0\0" + b"mif1" + brand) + meta + box(b"mdat", b"\x01" * 64) + extra


def gif(frames=3, size=(6, 4)):
    colors = [(40 * n % 256, 90, 200 - n) for n in range(frames)]
    first, *rest = [Image.new("RGB", size, color) for color in colors]
    out = io.BytesIO()
    first.save(out, "GIF", **({"save_all": True, "append_images": rest, "duration": 50, "loop": 0} if rest else {}))
    return out.getvalue()


def gif_blocks(width=6, height=4, frames=1, frame=None, tail=b"\x3b"):
    """A hand-built GIF: a valid header and color table, then the same frame block repeated."""
    left, top, wide, high = frame or (0, 0, width, height)
    numbers = b"".join(n.to_bytes(2, "little") for n in (left, top, wide, high))
    block = b"\x2c" + numbers + b"\x00" + b"\x02\x02\x4c\x01\x00"
    return (b"GIF89a" + width.to_bytes(2, "little") + height.to_bytes(2, "little") + b"\x80\0\0" + b"\0" * 6
            + block * frames + tail)


def noisy_jpeg(side=1400):
    rng = random.Random(7)
    image = Image.frombytes("RGB", (side, side), bytes(rng.getrandbits(8) for _ in range(side * side * 3)))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=95)
    return out.getvalue()


class ImageLimitTests(unittest.TestCase):
    def test_heic_is_checked_structurally_and_sized(self):
        info = image_capture.inspect(heif(), "image/heic")
        self.assertEqual((info["width"], info["height"]), (4032, 3024))
        self.assertEqual(image_capture.inspect(heif(brand=b"mif1"), "image/heif")["width"], 4032)

    def test_malformed_heic_is_refused(self):
        for raw, reason in ((heif(extra=b"junk"), "trailing data"), (heif(brand=b"avif"), "avif brand"), (heif(brand=b"msf1"), "sequence brand"),
                            (heif()[:-10], "truncated"), (heif(width=12000, height=9000), "dimensions")):
            with self.subTest(reason), self.assertRaises(ValueError):
                image_capture.inspect(raw, "image/heic")

    def test_a_gif_keeps_its_animation_and_reports_its_frames(self):
        for count in (1, 3):
            with self.subTest(frames=count):
                info = image_capture.inspect(gif(count), "image/gif")
                self.assertEqual((info["width"], info["height"], info["frames"]), (6, 4, count))
        self.assertNotIn("frames", image_capture.inspect(noisy_jpeg(8), "image/jpeg"))

    def test_malformed_gif_is_refused(self):
        good = gif()
        for raw, reason in ((good + b"junk", "trailing data"), (good[:-1], "no trailer"), (good[:-9], "truncated"),
                            (good[:10], "short header"), (gif_blocks(frames=0), "no frame"),
                            (gif_blocks(tail=b"\x99\x3b"), "unknown block"),
                            (gif_blocks(frame=(1, 0, 6, 4)), "frame outside the canvas"),
                            (gif_blocks(), "pixels missing from a frame"), (b"GIF88a" + good[6:], "signature")):
            with self.subTest(reason), self.assertRaises(ValueError):
                image_capture.inspect(raw, "image/gif")
        with self.assertRaisesRegex(ValueError, "signature"):
            image_capture.inspect(good, "image/png")

    def test_a_small_gif_that_expands_too_far_is_refused_before_decoding(self):
        cases = ((gif_blocks(12000, 10), "dimensions"), (gif_blocks(9000, 9000), "dimensions"),
                 (gif_blocks(frames=image_capture.MAX_FRAMES + 1), "frames"),
                 (gif_blocks(5000, 5000, frames=21), "frames"))
        with mock.patch.object(image_capture.Image, "open", side_effect=AssertionError("decoded")):
            for raw, reason in cases:
                with self.subTest(reason, size=len(raw)), self.assertRaisesRegex(ValueError, reason):
                    image_capture.inspect(raw, "image/gif")

    def test_a_whole_phone_photo_fits(self):
        raw = noisy_jpeg()
        self.assertGreater(len(raw), 512 * 1024)
        self.assertEqual(image_capture.inspect(raw, "image/jpeg")["size_bytes"], len(raw))
        with self.assertRaises(ValueError):
            image_capture._check_size(b"x" * (image_capture.MAX_BYTES + 1))


class RelayPathTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def test_paths_follow_cores_rules(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            gizmo_relay.read_local("relative.jpg")
        hidden = self.dir / ".secret" / "a.txt"
        hidden.parent.mkdir()
        hidden.write_text("x")
        with self.assertRaisesRegex(ValueError, "hidden"):
            gizmo_relay.read_local(str(hidden))
        with self.assertRaisesRegex(ValueError, "no file"):
            gizmo_relay.read_local(str(self.dir / "missing.jpg"))

    def test_chat_upload_folders_are_allowed_but_other_hidden_folders_are_not(self):
        from unittest.mock import patch
        home = self.dir / "home"
        upload = home / ".claude" / "uploads" / "session-1" / "photo.jpg"
        upload.parent.mkdir(parents=True)
        upload.write_bytes(b"fictional")
        codex = home / ".codex" / "attachments" / "a.png"
        codex.parent.mkdir(parents=True)
        codex.write_bytes(b"fictional")
        secret = home / ".claude" / "settings" / "x.txt"
        secret.parent.mkdir(parents=True)
        secret.write_text("no")
        nested = home / ".claude" / "uploads" / ".hidden" / "y.jpg"
        nested.parent.mkdir(parents=True)
        nested.write_bytes(b"no")
        with patch.object(Path, "home", return_value=home):
            self.assertEqual(gizmo_relay.read_local(str(upload))[1], b"fictional")
            self.assertEqual(gizmo_relay.read_local(str(codex))[1], b"fictional")
            for path in (secret, nested):
                with self.assertRaisesRegex(ValueError, "hidden"):
                    gizmo_relay.read_local(str(path))

    def test_image_paths_become_bytes_and_text_files_become_content(self):
        photo = self.dir / "photo.heic"
        photo.write_bytes(heif())
        args = gizmo_relay.resolve_paths("capture_image", {"path": str(photo), "mime_type": "image/heic"})
        self.assertNotIn("path", args)
        self.assertEqual(base64.b64decode(args["data_base64"]), heif())
        self.assertEqual(args["filename"], "photo.heic")
        notes = self.dir / "notes.md"
        notes.write_text("Fictional notes.")
        self.assertEqual(gizmo_relay.resolve_paths("capture_file", {"path": str(notes)})["content"], "Fictional notes.")
        with self.assertRaisesRegex(ValueError, "capture_image"):
            gizmo_relay.resolve_paths("capture_file", {"path": str(photo)})


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = fixtures.synthetic_workspace(self.tmp / "ws", "Large images")
        self.sock = self.tmp / "run" / "core.sock"
        log = open(self.tmp / "server.log", "ab")
        self.addCleanup(log.close)
        self.server = subprocess.Popen([sys.executable, str(HERE / "gateway.py"), "--workspace", str(self.root),
                                        "--write", "--apply", "serve-socket", "--socket", str(self.sock)],
                                       stdout=subprocess.DEVNULL, stderr=log)
        self.addCleanup(lambda: self.server.poll() is None and self.server.kill())
        deadline = time.monotonic() + 20
        while not self.sock.exists() and time.monotonic() < deadline:
            time.sleep(0.05)

    def test_save_by_path_and_read_back_as_a_local_file(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        jpeg = self.tmp / "big.jpg"
        jpeg.write_bytes(noisy_jpeg())
        photo = self.tmp / "phone.heic"
        photo.write_bytes(heif())
        params = StdioServerParameters(command=sys.executable, args=[str(HERE / "gizmo_relay.py"), "--socket", str(self.sock)],
                                       env={"PATH": os.environ.get("PATH", ""), "TMPDIR": str(self.tmp)})

        async def scenario():
            async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                out = {}
                for name, path, mime in (("jpeg", jpeg, "image/jpeg"), ("heic", photo, "image/heic")):
                    rev = (await session.call_tool("discover", {})).structuredContent["revision"]
                    saved = await session.call_tool("capture_image", {
                        "operation_id": f"op-img-{name}", "expected_revision": rev, "mime_type": mime,
                        "path": str(path), "title": f"Fictional {name}", "author": "Test", "captured": "2026-12-07"})
                    self.assertFalse(saved.isError, saved.content)
                    source = saved.structuredContent["result"]["source_id"]
                    back = await session.call_tool("get_image_original", {"source_id": source})
                    self.assertFalse(back.isError, back.content)
                    out[name] = (path, json.loads(back.content[0].text))
                return out

        for name, (path, returned) in asyncio.run(scenario()).items():
            holder = returned.get("result", returned)
            with self.subTest(name):
                self.assertNotIn("data_base64", holder)
                self.assertEqual(Path(holder["saved_to"]).read_bytes(), path.read_bytes())
        self.server.send_signal(signal.SIGTERM)
        self.server.wait(20)


if __name__ == "__main__":
    unittest.main()
