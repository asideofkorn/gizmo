"""A saved file's own name, folder, source ID and fingerprint; backfill; kind-aware duplicate flags.
All names and files are fictional."""
import base64
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import gizmo_core

from core import Core
import file_origins
import gateway
import gizmo_relay
import provenance

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)


def sha(text):
    return hashlib.sha256(text.encode() if isinstance(text, str) else text).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.root = self.tmp / "ws"
        self.root.mkdir()
        (self.root / ".gizmo-workspace").touch()
        git(self.root, "init", "-q")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")
        self.files = self.tmp / "files"
        self.core = Core(self.root, writable=True, file_roots=[self.files])
        self.day1 = self.put("Recorder/class-day-1-33FA8C/transcript.md", "Day one: fictional transcript.\n")
        self.day2 = self.put("Recorder/class-day-2-DA959A/transcript.md", "Day two: fictional transcript.\n")

    def put(self, relative, text):
        path = self.files / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
        return path

    def rev(self):
        return self.core.discover()["revision"]

    def save(self, op, **kwargs):
        return self.core.capture_file(operation_id=op, expected_revision=self.rev(), **kwargs)["result"]

    def with_files(self, facts):
        token = provenance.FILES.set(facts)
        self.addCleanup(provenance.FILES.reset, token)


class SourceTests(Base):
    def test_a_downloaded_file_keeps_its_page_and_note_and_is_found_by_url(self):
        page = "https://talks.example.invalid/fictional-talk"
        saved = self.save("op-page", path=str(self.day1), source_url=page, source_ref="video:FICT01",
                          media_note="Automatic transcript; the publisher's summary precedes it.")
        self.assertEqual((saved["source-url"], saved["media_note"]),
                         (page, "Automatic transcript; the publisher's summary precedes it."))
        found = self.core.find_input_captures(source_url=page)["matches"]
        self.assertEqual([row["source_id"] for row in found], [saved["source_id"]])
        plain = self.save("op-plain", path=str(self.day2))
        self.assertNotIn("source-url", plain)
        self.assertNotIn("media_note", plain)

    def test_bad_source_urls_and_empty_notes_are_refused_before_writing(self):
        for url in ("ftp://files.example.invalid/a.md", "talks.example.invalid/a", "https://u:p@example.invalid/a",
                    "https://example.invalid/a\nb", "https://example.invalid/" + "a" * 2048, "", 7,
                    " https://example.invalid/a", "https://example.invalid/a ", "https://example.invalid/a b",
                    "https://example.invalid/a\u2028b", "https://[::1/a", "https://example.invalid:port/a"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "HTTP\\(S\\) source URL"):
                self.save("op-bad-url", path=str(self.day1), source_url=url)
        with self.assertRaisesRegex(ValueError, "media note"):
            self.save("op-bad-note", path=str(self.day1), media_note="  ")
        self.assertEqual(self.core.get_capture_receipt("op-bad-url")["status"], "not_found")
        self.assertEqual(self.core.get_capture_receipt("op-bad-note")["status"], "not_found")

    def test_a_file_keeps_an_offset_timestamp_with_a_date_only_path(self):
        saved = self.save("op-stamp", path=str(self.day1), captured="2026-01-01T17:20:42-08:00")
        self.assertEqual(saved["captured"], "2026-01-01T17:20:42-08:00")
        path = self.core.get_context(saved["source_id"], "inputs")["matches"][0]["path"]
        self.assertTrue(path.startswith("inputs/2026-01-01-"), path)
        with self.assertRaisesRegex(ValueError, "timezone offset"):
            self.save("op-naive", path=str(self.day2), captured="2026-01-01T17:20:42")

    def test_an_image_keeps_a_utc_timestamp_in_either_spelling(self):
        for op, stamp in (("op-img-z", "2026-01-02T03:04:05Z"), ("op-img-utc", "2026-01-02T03:04:05+00:00")):
            with self.subTest(stamp=stamp):
                saved = self.core.capture_image(operation_id=op, expected_revision=self.rev(), mime_type="image/png",
                                                data_base64=base64.b64encode(PNG).decode(), captured=stamp)["result"]
                self.assertEqual(saved["captured"], stamp)
                path = self.core.get_context(saved["source_id"], "inputs")["matches"][0]["path"]
                self.assertTrue(path.startswith("inputs/2026-01-02-"), path)
        with self.assertRaisesRegex(ValueError, "timezone offset"):
            self.core.capture_image(operation_id="op-img-naive", expected_revision=self.rev(), mime_type="image/png",
                                    data_base64=base64.b64encode(PNG).decode(), captured="2026-01-02T03:04:05")


class RelayTests(Base):
    def test_a_chats_name_is_kept_and_the_files_own_facts_travel_in_meta(self):
        meta = {}
        args = gizmo_relay.resolve_paths("capture_file", {"path": str(self.day1), "filename": "Day 1 transcript.md"}, meta)
        self.assertEqual(args["filename"], "Day 1 transcript.md")
        self.assertNotIn("path", args)
        self.assertEqual(meta[gizmo_relay.META_FILE], {"name": "transcript.md", "folder": "class-day-1-33FA8C",
                                                       "sha256": sha(args["content"]), "size": 31})
        plain = gizmo_relay.resolve_paths("capture_file", {"path": str(self.day1)}, {})
        self.assertEqual(plain["filename"], "transcript.md")

    def test_lookup_paths_become_fingerprints(self):
        meta = {}
        args = gizmo_relay.resolve_paths("find_input_captures", {"paths": [str(self.day1), str(self.day2)]}, meta)
        self.assertEqual(args, {"content_sha256": [sha(self.day1.read_bytes()), sha(self.day2.read_bytes())]})
        self.assertEqual([f["folder"] for f in meta[gizmo_relay.META_FILES]], ["class-day-1-33FA8C", "class-day-2-DA959A"])

    def test_gateway_reads_only_well_formed_file_facts(self):
        good = {"sha256": "a" * 64, "name": "transcript.md", "folder": "class-day-1-33FA8C"}
        meta = SimpleNamespace(model_extra={provenance.META_FILE: good, "other": 1})
        server = SimpleNamespace(get_context=lambda: SimpleNamespace(request_context=SimpleNamespace(meta=meta)))
        self.assertEqual(gateway._call_files(server), {"file": good})
        self.assertIsNone(provenance.files({provenance.META_FILE: {"sha256": "nope", "name": "x"}}))
        self.assertEqual(provenance.files({provenance.META_FILE: {"sha256": "b" * 64, "name": "../x", "folder": "a/b"}}),
                         {"file": {"sha256": "b" * 64}})


class SaveTests(Base):
    def test_relay_facts_are_recorded_only_for_the_same_bytes(self):
        text = self.day1.read_text()
        self.with_files({"file": {"sha256": sha(text), "name": "transcript.md", "folder": "class-day-1-33FA8C"}})
        row = self.save("op-a", content=text, filename="Day 1 transcript.md", source_ref="recorder:33FA8C")
        self.assertEqual((row["filename"], row["original_filename"], row["source_folder"], row["source_ref"]),
                         ("Day 1 transcript.md", "transcript.md", "class-day-1-33FA8C", "recorder:33FA8C"))
        other = self.save("op-b", content="Different bytes.\n", filename="notes.md")
        self.assertNotIn("original_filename", other)

    def test_core_reading_a_path_keeps_both_names(self):
        row = self.save("op-c", path=str(self.day2), filename="Day 2 transcript.md")
        self.assertEqual((row["filename"], row["original_filename"], row["source_folder"]),
                         ("Day 2 transcript.md", "transcript.md", "class-day-2-DA959A"))
        plain = self.save("op-d", path=str(self.day1))
        self.assertEqual(plain["filename"], "transcript.md")

    def test_repeats_are_saved_and_reported(self):
        first = self.save("op-e", content="Same bytes.\n", source_ref="recorder:AAA111")
        second = self.save("op-f", content="Same bytes.\n", filename="copy.md")
        self.assertEqual(second["same_content_as"], [first["source_id"]])
        self.assertIn("withdraw_input", second["duplicate_note"])
        third = self.save("op-g", content="Edited bytes.\n", source_ref="recorder:AAA111")
        self.assertEqual(third["same_source_ref_as"], [first["source_id"]])
        self.assertNotIn("same_content_as", third)
        typed = self.core.capture_input(operation_id="op-h", title="Pasted", input_type="observation",
                                        content="Same bytes.\n", coverage="full", author="User", captured=None,
                                        tags=["t"], expected_revision=self.rev())["result"]
        self.assertEqual(typed["same_content_as"], sorted([first["source_id"], second["source_id"]]))

    def test_source_ref_must_not_be_a_path(self):
        with self.assertRaisesRegex(ValueError, "never a local path"):
            self.save("op-i", content="x\n", source_ref="/Users/someone/file.md")


class LookupTests(Base):
    def test_fingerprints_report_saved_and_unsaved_files(self):
        saved = self.save("op-j", path=str(self.day1))
        image = self.core.capture_image(operation_id="op-k", expected_revision=self.rev(), mime_type="image/png",
                                        data_base64=base64.b64encode(PNG).decode(), source_ref="phone:IMG_1")["result"]
        found = self.core.find_input_captures(paths=[str(self.day1), str(self.day2)], content_sha256=[sha(PNG)])
        self.assertEqual((found["status"], found["already_saved"], found["not_saved"]), ("matches", 2, 1))
        by_sha = {f["sha256"]: f for f in found["fingerprints"]}
        self.assertEqual(by_sha[sha(self.day1.read_bytes())]["saved"][0]["source_id"], saved["source_id"])
        self.assertEqual(by_sha[sha(self.day2.read_bytes())]["folder"], "class-day-2-DA959A")
        self.assertEqual(by_sha[sha(PNG)]["saved"][0]["source_id"], image["source_id"])
        self.assertEqual(self.core.find_input_captures(source_ref="phone:IMG_1")["source_ref_matches"][0]["source_id"],
                         image["source_id"])
        self.assertEqual(self.core.find_input_captures(content_sha256=["c" * 64])["status"], "no_match")

    def test_relay_names_come_back_with_fingerprints(self):
        digest = sha(self.day2.read_bytes())
        self.with_files({"files": [{"sha256": digest, "name": "transcript.md", "folder": "class-day-2-DA959A"}]})
        found = Core(self.root).find_input_captures(content_sha256=[digest])
        self.assertEqual(found["fingerprints"][0]["folder"], "class-day-2-DA959A")

    def test_lookup_refusals(self):
        with self.assertRaisesRegex(ValueError, "Give a source_url"):
            self.core.find_input_captures()
        with self.assertRaisesRegex(ValueError, "64-character"):
            self.core.find_input_captures(content_sha256=["abc"])
        with self.assertRaises(PermissionError):
            Core(self.root).find_input_captures(paths=[str(self.day1)])


class BackfillTests(Base):
    def test_matching_bytes_on_disk_fill_in_the_files_own_name_and_folder(self):
        one = self.save("op-l", content=self.day1.read_text(), filename="transcript.md")["source_id"]
        two = self.save("op-m", content=self.day2.read_text(), filename="transcript.md")["source_id"]
        both = self.save("op-n", content="Copied twice.\n")["source_id"]
        self.put("A/shared.md", "Copied twice.\n")
        self.put("B/shared.md", "Copied twice.\n")
        self.save("op-o", content="Not on disk.\n")
        revision, state = self.core.store.read()
        plan = file_origins.plan(state, file_origins.scan([self.files]))
        self.assertEqual({m["source_id"]: m["source_folder"] for m in plan["matched"]},
                         {one: "class-day-1-33FA8C", two: "class-day-2-DA959A"})
        self.assertEqual(plan["ambiguous"][0]["source_id"], both)
        self.assertEqual(plan["unmatched"], 1)
        done = self.core.backfill_file_origins("op-backfill-1", plan["matched"], revision)["result"]
        self.assertEqual(sorted(done["applied"]), sorted([one, two]))
        row = self.core.find_input_captures(content_sha256=[sha(self.day1.read_bytes())])["fingerprints"][0]["saved"][0]
        self.assertEqual((row["original_filename"], row["source_folder"]), ("transcript.md", "class-day-1-33FA8C"))
        _, state = self.core.store.read()
        self.assertEqual(state["inputs"][one]["origin_backfill"]["matched_by"], "sha256")
        self.assertEqual(file_origins.plan(state, file_origins.scan([self.files]))["matched"], [])

    def test_the_cli_reports_without_writing_unless_applied(self):
        self.save("op-p", content=self.day1.read_text())
        import sys
        from io import StringIO
        from unittest import mock
        for extra, applied in (([], False), (["--apply"], True)):
            out = StringIO()
            argv = ["gizmo-core", "--workspace", str(self.root), *(["--write"] if applied else []),
                    "backfill-file-origins", "--scan", str(self.files), *extra]
            with mock.patch.object(sys, "argv", argv), mock.patch("sys.stdout", out):
                gateway.main()
            report = json.loads(out.getvalue())
            self.assertEqual(report["matched"], 1)
            self.assertEqual("result" in report, applied)
        _, state = Core(self.root).store.read()
        self.assertTrue(any(r.get("original_filename") for r in state["inputs"].values()))


class KindTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / ".gizmo-workspace").touch()
        git(root, "init", "-q")
        git(root, "add", ".")
        git(root, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")
        self.core = Core(root, writable=True)
        self.note = self.core.capture_input(operation_id="op-note", title="Course", input_type="observation",
                                            content="A course by Avery Quill.", coverage="full", author="User",
                                            captured=None, tags=["t"], expected_revision=self.rev())["result"]["source_id"]
        self.person = self.entity("op-person", "Avery Quill", "person")

    def rev(self):
        return self.core.discover()["revision"]

    def entity(self, op, label, kind=None):
        return self.core.capture_entity(operation_id=op, label=label, kind=kind, sources=[self.note],
                                        expected_revision=self.rev())["result"]

    def test_name_overlap_across_kinds_is_not_a_duplicate(self):
        course = self.entity("op-course", "Practical Taste (Avery Quill, Fictional School)", "course")
        self.assertEqual(course["possible_same_as"], [])
        same_kind = self.entity("op-alias", "Avery Quill Jr", "person")
        self.assertEqual([p["entity_id"] for p in same_kind["possible_same_as"]], [self.person["entity_id"]])
        exact = self.entity("op-exact", "Avery Quill", "pet")
        # An exact name is still flagged across kinds; the partial "Avery Quill Jr" is not.
        self.assertEqual([p["entity_id"] for p in exact["possible_same_as"]], [self.person["entity_id"]])

    def test_an_older_flag_disappears_once_the_kinds_differ(self):
        course = self.entity("op-course2", "Practical Taste (Avery Quill)")
        self.assertEqual(len(course["possible_same_as"]), 1)
        self.core.correct_entity(operation_id="op-kind", entity_id=course["entity_id"], reason="It is a course.",
                                 kind="course", expected_revision=self.rev())
        found = self.core.resolve_entity("Practical Taste")["candidates"][0]
        self.assertEqual(found["possible_same_as"], [])
        self.assertEqual(self.core.identity_questions(status="all", entity_id=course["entity_id"])["total"], 0)


class RelayEndToEndTests(unittest.TestCase):
    """Through the real relay and shared server: a chat's name is kept and the file's own facts arrive."""

    def setUp(self):
        import os, sys, time
        import fixtures
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.root = fixtures.synthetic_workspace(self.tmp / "ws", "File identity")
        self.sock = self.tmp / "run" / "core.sock"
        log = open(self.tmp / "server.log", "ab")
        self.addCleanup(log.close)
        here = Path(gizmo_core.RUNTIME)
        self.server = subprocess.Popen([sys.executable, str(here / "gateway.py"), "--workspace", str(self.root),
                                        "--write", "--apply", "serve-socket", "--socket", str(self.sock)],
                                       stdout=subprocess.DEVNULL, stderr=log)
        self.addCleanup(lambda: self.server.poll() is None and self.server.kill())
        deadline = time.monotonic() + 20
        while not self.sock.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.relay = [str(here / "gizmo_relay.py"), "--socket", str(self.sock)]
        self.env = {"PATH": os.environ.get("PATH", ""), "TMPDIR": str(self.tmp)}

    def test_relay_save_and_lookup(self):
        import asyncio, signal, sys
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        folder = self.tmp / "Recorder" / "class-day-1-33FA8C"
        folder.mkdir(parents=True)
        transcript = folder / "transcript.md"
        transcript.write_text("Fictional class transcript.\n")
        unsaved = folder / "notes.md"
        unsaved.write_text("Not saved yet.\n")
        params = StdioServerParameters(command=sys.executable, args=self.relay, env=self.env)

        async def scenario():
            async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                rev = (await session.call_tool("discover", {})).structuredContent["revision"]
                saved = await session.call_tool("capture_file", {
                    "operation_id": "op-e2e-file", "expected_revision": rev, "path": str(transcript),
                    "filename": "Class day 1 transcript.md", "source_ref": "recorder:33FA8C"})
                self.assertFalse(saved.isError, saved.content)
                looked = await session.call_tool("find_input_captures", {"paths": [str(transcript), str(unsaved)]})
                self.assertFalse(looked.isError, looked.content)
                return saved.structuredContent["result"], looked.structuredContent

        row, found = asyncio.run(scenario())
        self.assertEqual((row["filename"], row["original_filename"], row["source_folder"], row["source_ref"]),
                         ("Class day 1 transcript.md", "transcript.md", "class-day-1-33FA8C", "recorder:33FA8C"))
        self.assertEqual((found["already_saved"], found["not_saved"]), (1, 1))
        names = {f["name"]: f for f in found["fingerprints"]}
        self.assertEqual(names["transcript.md"]["saved"][0]["source_id"], row["source_id"])
        self.assertEqual(names["notes.md"]["saved"], [])
        self.server.send_signal(signal.SIGTERM)
        self.server.wait(20)


if __name__ == "__main__":
    unittest.main()
