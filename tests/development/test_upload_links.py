"""One-time upload links: the link, the page, the upload record and get_upload, on a fictional workspace."""
import base64
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

from PIL import Image

import fixtures
import gizmo_core

core_module = gizmo_core.load("core")
uploads = gizmo_core.load("uploads")
upload_server = gizmo_core.load("upload_server")
upload_tools = gizmo_core.load("upload_tools")
file_metadata = gizmo_core.load("file_metadata")
gateway = gizmo_core.load("gateway")

PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
DEVICE_MAKE, DEVICE_MODEL = "Fictive Optics", "Pocket 9"


def box(kind, payload=b""):
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def exif_block(taken="2026:11:02 14:05:09", offset="+02:00", gps=True, device=True, comment=None,
               exposure=True, software=None):
    exif = Image.Exif()
    if device:
        exif[0x010F], exif[0x0110] = DEVICE_MAKE, DEVICE_MODEL
    if software:
        exif[0x0131] = software
    inner = exif.get_ifd(0x8769)
    if taken:
        inner[0x9003] = taken
    if offset:
        inner[0x9011] = offset
    if exposure:
        inner[0x829A] = (1, 120)
    if comment:
        inner[0x9286] = comment
    if gps:
        where = exif.get_ifd(0x8825)
        where.update(gps if isinstance(gps, dict) else
                     {1: "S", 2: (33.0, 51.0, 54.0), 3: "W", 4: (70.0, 39.0, 0.0), 0x1F: 8.0})
    return exif.tobytes()


def jpeg(exif=None, size=(4, 3)):
    out = io.BytesIO()
    Image.new("RGB", size, (90, 120, 30)).save(out, "JPEG", **({"exif": exif} if exif else {}))
    return out.getvalue()


def png(exif=None):
    out = io.BytesIO()
    Image.new("RGB", (5, 2), (10, 20, 30)).save(out, "PNG", **({"exif": exif} if exif else {}))
    return out.getvalue()


def gif():
    first, second = (Image.new("RGB", (5, 2), color) for color in ("red", "blue"))
    out = io.BytesIO()
    first.save(out, "GIF", save_all=True, append_images=[second])
    return out.getvalue()


def heic(exif=None):
    """A structurally complete HEIC with an optional Exif item located through iinf and iloc."""
    ispe = box(b"ispe", b"\0\0\0\0" + (640).to_bytes(4, "big") + (480).to_bytes(4, "big"))
    ftyp = box(b"ftyp", b"heic\0\0\0\0mif1heic")
    payload = (6).to_bytes(4, "big") + exif if exif else b""

    def meta(offset):
        children = box(b"iprp", box(b"ipco", ispe))
        if exif:
            infe = box(b"infe", b"\x02\0\0\0" + (1).to_bytes(2, "big") + b"\0\0" + b"Exif" + b"\0")
            children = box(b"iinf", b"\0\0\0\0" + (1).to_bytes(2, "big") + infe) + box(
                b"iloc", b"\0\0\0\0" + bytes([0x44, 0x00]) + (1).to_bytes(2, "big") + (1).to_bytes(2, "big")
                + b"\0\0" + (1).to_bytes(2, "big") + offset.to_bytes(4, "big") + len(payload).to_bytes(4, "big")) + children
        return box(b"meta", b"\0\0\0\0" + children)

    start = len(ftyp) + len(meta(0)) + 8
    return ftyp + meta(start) + box(b"mdat", payload + b"\x01" * 64)


def multipart(files, fields=None):
    boundary = "fictionalBoundary7d1"
    body = b""
    for name, mime, raw in files:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"{name}\"\r\n"
                 f"Content-Type: {mime}\r\n\r\n").encode() + raw + b"\r\n"
    for key, value in (fields or {}).items():
        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode()
    body += f"--{boundary}--\r\n".encode()
    return body, "multipart/form-data; boundary=" + boundary


class UploadCase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Upload links")
        self.core = core_module.Core(self.root, writable=True)
        self.clock = [time.time()]
        patcher = mock.patch.object(uploads, "CLOCK", lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        uploads.Links(self.core.store).configure("public_url", "https://uploads.example")
        self.lines = []
        self.server = upload_server.build_server(self.core, port=0, log=self.lines.append,
                                                 limiter=upload_server.Limiter(limit=1000))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def link(self, **context):
        made = self.core.create_upload_link(**context)
        return made, made["link"].rsplit("/", 1)[1]

    def request(self, secret, files=None, fields=None, method=None):
        if files is None and fields is None:
            req = urllib.request.Request(f"{self.base}/u/{secret}", method=method or "GET")
        else:
            body, content_type = multipart(files or [], fields)
            req = urllib.request.Request(f"{self.base}/u/{secret}", data=body, headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(req) as answer:
                return answer.status, dict(answer.headers), answer.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), error.read().decode()


class LinkTests(UploadCase):
    def test_a_png_jpeg_heic_gif_and_pdf_are_saved_through_one_link(self):
        files = [("screen.png", "image/png", png()), ("IMG_0042.jpg", "image/jpeg", jpeg(exif_block())),
                 ("IMG_0043.heic", "image/heic", heic(exif_block())), ("manual.pdf", "application/pdf", PDF),
                 ("steps.gif", "image/gif", gif())]
        made, secret = self.link(title="Valve and adapter", why="photos of the cylinder valve, to match an adapter",
                                 tags=["workshop"], sensitivity="sensitive")
        self.assertEqual(made["status"], "waiting")
        self.assertNotIn("reminder", made)
        self.assertNotIn(made["upload_id"][7:], made["link"])
        status, _, page = self.request(secret, files)
        self.assertEqual(status, 200)
        self.assertIn("5 of 5 saved", page)
        self.assertIn("safe to close", page)
        self.assertIn("IMG_0042.jpg: saved, with its date and location", page)
        self.assertIn("screen.png: saved, without a date or location", page)
        record = self.core.get_upload(made["upload_id"])
        self.assertEqual(record["status"], "complete")
        self.assertEqual(record["why_given_by"], "assistant")
        self.assertEqual([f["mime_type"] for f in record["files"]],
                         ["image/png", "image/jpeg", "image/heic", "application/pdf", "image/gif"])
        for entry, (name, _, raw) in zip(record["files"], files):
            self.assertEqual((entry["result"], entry["original_filename"], entry["size_bytes"]),
                             ("saved", name, len(raw)))
            original = self.core.get_image_original(entry["source_id"])
            self.assertEqual(base64.b64decode(original["data_base64"]), raw)  # kept exactly as received
            row = self.core.get_context(entry["source_id"], "inputs")["matches"][0]
            self.assertEqual((row["upload_id"], row["sensitivity"]), (made["upload_id"], "sensitive"))
            self.assertIn("workshop", row["tags"])
            self.assertEqual(row["original_filename"], name)

    def test_used_expired_cancelled_and_unknown_links_get_the_same_answer(self):
        _, used = self.link()
        self.assertEqual(self.request(used, [("a.png", "image/png", png())])[0], 200)
        _, expired = self.link(minutes=1)
        cancelled_link, cancelled = self.link()
        self.core.update_upload("op-cancel-1", cancelled_link["upload_id"], cancel=True)
        self.assertEqual(self.core.get_upload(cancelled_link["upload_id"])["status"], "cancelled")
        self.clock[0] += 61
        answers = set()
        for secret in (used, expired, cancelled, "Zm9yZ2VkLWxpbmstc2VjcmV0LXRoYXQtaXMtbG9uZw", "short"):
            for files in (None, [("b.png", "image/png", png())]):
                status, _, page = self.request(secret, files)
                self.assertEqual(status, 404)
                answers.add(page)
        self.assertEqual(len(answers), 1)
        self.assertIn("This upload link can&#x27;t be used", answers.pop())

    def test_an_oversized_file_and_a_mismatched_type_fail_on_their_own(self):
        made, secret = self.link()
        big = b"\xff\xd8\xff" + b"\0" * (20 * 1024 * 1024)
        status, _, page = self.request(secret, [("big.jpg", "image/jpeg", big), ("photo.png", "image/png", jpeg()),
                                                ("fine.png", "image/png", png())])
        self.assertEqual(status, 200)
        record = self.core.get_upload(made["upload_id"])
        self.assertEqual(record["status"], "partly_complete")
        big_entry, mismatch, fine = record["files"]
        self.assertEqual((big_entry["result"], big_entry["reason"]), ("failed", "The file is larger than 20 MiB."))
        self.assertEqual((mismatch["result"], mismatch["reason"]),
                         ("failed", "The file's content doesn't match its type."))
        self.assertEqual(fine["result"], "saved")
        self.assertIn("1 of 3 saved", page)

    def test_a_submission_with_nothing_saved_leaves_the_link_open(self):
        made, secret = self.link()
        self.request(secret, [("notes.txt", "text/plain", b"plain text")])
        self.assertEqual(self.core.get_upload(made["upload_id"])["status"], "waiting")
        status, _, _ = self.request(secret, [("ok.png", "image/png", png())])
        self.assertEqual(status, 200)
        self.assertEqual(self.core.get_upload(made["upload_id"])["status"], "complete")

    def test_more_than_ten_files_are_refused_whole_and_the_link_stays_open(self):
        made, secret = self.link()
        files = [(f"p{i}.jpg", "image/jpeg", jpeg(size=(4 + i, 3))) for i in range(11)]
        status, _, page = self.request(secret, files)
        self.assertEqual(status, 413)
        self.assertIn("at most 10 files", page)
        record = self.core.get_upload(made["upload_id"])
        self.assertEqual((record["status"], record["files"]), ("waiting", []))
        with self.assertRaises(upload_tools.TooManyFiles):
            self.core.save_submission(secret, files)
        self.assertEqual(self.request(secret, files[:10])[0], 200)
        self.assertEqual(self.core.get_upload(made["upload_id"])["saved"], 10)

    def test_without_public_url_the_tool_says_uploads_are_not_set_up(self):
        uploads.Links(self.core.store).configure("public_url", "")
        made = self.core.create_upload_link(title="Anything")
        self.assertEqual(made["status"], "not_set_up")
        self.assertNotIn("link", made)

    def test_page_shows_only_its_title_and_forbids_caching_framing_and_referrers(self):
        made, secret = self.link(title="Fictional receipts", media_note="Kept private", tags=["hidden-tag"])
        status, headers, page = self.request(secret)
        self.assertEqual(status, 200)
        self.assertIn("Fictional receipts", page)
        self.assertIn(made["upload_id"][-6:], page)
        self.assertNotIn(made["upload_id"], page)
        for absent in ("Kept private", "hidden-tag", "<script", "http://", "https://", "@import", "url("):
            self.assertNotIn(absent, page)
        self.assertIn('capture=environment', page)
        self.assertIn("Location", page)  # the one line on keeping a photo's location
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])

    def test_the_secret_is_random_hashed_and_unrelated_to_the_upload_id(self):
        made, secret = self.link()
        self.assertGreaterEqual(len(base64.urlsafe_b64decode(secret + "==")) * 8, 128)
        raw = uploads.Links(self.core.store).path.read_bytes()
        self.assertNotIn(secret.encode(), raw)
        self.assertIn(uploads.secret_hash(secret).encode(), raw)
        self.assertNotIn(secret, json.dumps(self.core.get_upload(made["upload_id"])))

    def test_failed_attempts_are_limited_per_minute(self):
        self.server.shutdown()
        self.server.server_close()
        ticks = [0.0]
        self.server = upload_server.build_server(self.core, port=0, log=self.lines.append,
                                                 limiter=upload_server.Limiter(limit=3, clock=lambda: ticks[0]))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        _, secret = self.link()
        for _ in range(3):
            self.assertEqual(self.request("Zm9yZ2VkLWxpbmstc2VjcmV0LXRoYXQtaXMtbG9uZw")[0], 404)
        # More wrong links are turned away, but the person's own link still opens: a flood of guesses can't
        # lock them out.
        self.assertEqual(self.request("Zm9yZ2VkLWxpbmstc2VjcmV0LXRoYXQtaXMtbG9uZw")[0], 429)
        self.assertEqual(self.request(secret)[0], 200)
        ticks[0] += 61
        self.assertEqual(self.request("Zm9yZ2VkLWxpbmstc2VjcmV0LXRoYXQtaXMtbG9uZw")[0], 404)
        self.assertIn({"event": "upload_page", "method": "GET", "outcome": "rate_limited"}, self.lines)


class ReasonTests(UploadCase):
    def test_no_reason_succeeds_with_a_reminder_and_the_page_asks_for_one(self):
        made, secret = self.link(title="Fictional shelf")
        self.assertIn("No reason was given", made["reminder"])
        _, _, page = self.request(secret)
        self.assertIn("What are these for?", page)
        self.request(secret, [("a.png", "image/png", png())])
        record = self.core.get_upload(made["upload_id"])
        self.assertEqual(record["status"], "complete")
        self.assertIsNone(record["why"])
        self.assertEqual(record["why_note"], "No reason was given.")
        self.assertIn("offer once", record["reminder"])

    def test_a_reason_given_on_the_page_is_marked_as_from_the_page(self):
        made, secret = self.link()
        self.request(secret, [("a.png", "image/png", png())], {"why": "to compare paint colours", "note": "left wall"})
        record = self.core.get_upload(made["upload_id"])
        self.assertEqual((record["why"], record["why_given_by"], record["note"]),
                         ("to compare paint colours", "upload_page", "left wall"))
        self.assertEqual(record["note_given_by"], "upload_page")
        self.assertNotIn("reminder", record)

    def test_a_reason_is_not_asked_on_the_page_when_the_assistant_gave_one(self):
        _, secret = self.link(why="fictional warranty card")
        self.assertNotIn("What are these for?", self.request(secret)[2])

    def test_a_reason_added_afterward_is_kept_with_who_gave_it(self):
        made, secret = self.link()
        self.request(secret, [("a.png", "image/png", png())])
        self.core.update_upload("op-why-1", made["upload_id"], why="for the fictional insurance claim",
                                why_given_by="person")
        record = self.core.get_upload(made["upload_id"])
        self.assertEqual((record["why"], record["why_given_by"]), ("for the fictional insurance claim", "person"))
        self.assertIn("why_updated", record)

    def test_a_reason_can_be_added_before_anything_is_saved(self):
        made, _ = self.link()
        self.core.update_upload("op-why-2", made["upload_id"], why="fictional reason", why_given_by="assistant")
        record = self.core.get_upload(made["upload_id"])
        self.assertEqual((record["why"], record["why_given_by"], record["status"]),
                         ("fictional reason", "assistant", "waiting"))


class LifecycleTests(UploadCase):
    def test_an_unused_link_is_no_workspace_record_and_is_gone_after_seven_days(self):
        before = self.core.discover()["revision"]
        made, _ = self.link(title="Fictional lantern", why="lantern lantern")
        upload_id = made["upload_id"]
        self.assertEqual(self.core.discover()["revision"], before)  # no publication, no receipt
        _, state = self.core.store.read()
        self.assertNotIn("uploads", state)
        self.assertEqual(self.core.get_context(upload_id)["status"], "no_match")
        found = self.core.get_context("Fictional lantern")
        self.assertNotIn(upload_id, json.dumps(found))
        self.assertEqual(self.core.get_context("lantern", "inputs")["matches"], [])
        self.clock[0] += 16 * 60
        expired = self.core.get_upload(upload_id)
        self.assertEqual((expired["status"], expired["saved"]), ("expired", 0))
        self.assertIn("Nothing was saved", expired["nothing_saved"])
        self.clock[0] += 7 * 86400
        with self.assertRaisesRegex(ValueError, "No upload with this ID"):
            self.core.get_upload(upload_id)
        self.assertNotIn(upload_id, json.dumps(self.core.get_upload()))
        raw = uploads.Links(self.core.store).path.read_bytes()
        self.assertNotIn(b"Fictional lantern", raw.replace(b"\0", b""))

    def test_a_saved_upload_stays_after_seven_days(self):
        made, secret = self.link()
        self.request(secret, [("a.png", "image/png", png())])
        self.clock[0] += 30 * 86400
        self.assertEqual(self.core.get_upload(made["upload_id"])["status"], "complete")

    def test_from_a_saved_file_its_upload_id_leads_to_the_record_and_the_other_files(self):
        made, secret = self.link(title="Fictional bike parts", why="to order the right chain")
        self.request(secret, [("chain.jpg", "image/jpeg", jpeg()), ("cassette.png", "image/png", png())])
        first = self.core.get_upload(made["upload_id"])["files"][0]["source_id"]
        row = self.core.get_context(first, "inputs")["matches"][0]
        found = self.core.get_context(row["upload_id"])
        upload, *files = found["matches"]
        self.assertEqual((upload["kind"], upload["why"]), ("upload", "to order the right chain"))
        self.assertEqual([f["original_filename"] for f in files], ["chain.jpg", "cassette.png"])
        self.assertEqual(self.core.get_upload(row["upload_id"])["title"], "Fictional bike parts")

    def test_withdrawing_a_file_removes_its_metadata_and_updates_the_record(self):
        made, secret = self.link()
        self.request(secret, [("IMG_0042.jpg", "image/jpeg", jpeg(exif_block())), ("b.png", "image/png", png())])
        source = self.core.get_upload(made["upload_id"])["files"][0]["source_id"]
        self.core.withdraw_input("op-withdraw-1", source, "fictional request", self.core.discover()["revision"])
        record = self.core.get_upload(made["upload_id"])
        self.assertEqual(record["files"][0]["result"], "withdrawn")
        self.assertNotIn("original_filename", record["files"][0])
        self.assertEqual(record["saved"], 1)
        _, state = self.core.store.read()
        self.assertNotIn(DEVICE_MAKE, json.dumps(state))
        self.assertEqual(len(self.core.get_context(made["upload_id"])["matches"]), 2)

    def test_retrying_an_interrupted_submission_never_saves_a_file_twice(self):
        made, secret = self.link()
        files = [("a.png", "image/png", png()), ("b.jpg", "image/jpeg", jpeg())]
        original = upload_tools.UploadTools._save_one
        calls = []

        def interrupted(core, link, context, entries, position, *rest):
            calls.append(position)
            if position == 2 and len(calls) == 2:
                raise RuntimeError("process stopped")
            return original(core, link, context, entries, position, *rest)

        with mock.patch.object(upload_tools.UploadTools, "_save_one", interrupted):
            with self.assertRaises(RuntimeError):
                self.core.save_submission(secret, files)
        self.assertEqual(self.core.save_submission(secret, files)["status"], "complete")
        _, state = self.core.store.read()
        saved = [row for row in state["inputs"].values() if row.get("upload_id") == made["upload_id"]]
        self.assertEqual(len(saved), 2)
        with self.assertRaises(upload_tools.LinkRefused):
            self.core.save_submission(secret, files)

    def test_an_interrupted_upload_left_to_expire_reports_what_was_saved(self):
        made, secret = self.link()
        original = upload_tools.UploadTools._save_one

        def interrupted(core, link, context, entries, position, *rest):
            if position == 2:
                raise RuntimeError("process stopped")
            return original(core, link, context, entries, position, *rest)

        with mock.patch.object(upload_tools.UploadTools, "_save_one", interrupted):
            with self.assertRaises(RuntimeError):
                self.core.save_submission(secret, [("a.png", "image/png", png()), ("b.jpg", "image/jpeg", jpeg())])
        self.clock[0] += 8 * 86400
        record = self.core.get_upload(made["upload_id"])
        self.assertEqual((record["status"], record["saved"]), ("partly_complete", 1))
        with self.assertRaisesRegex(ValueError, "No upload with this ID"):
            self.core.update_upload("op-why-unknown", "upload-0123456789abcdef", why="fictional")


class GetUploadTests(UploadCase):
    def test_wait_returns_as_soon_as_the_upload_finishes(self):
        made, secret = self.link()
        threading.Timer(1.0, lambda: self.core.save_submission(secret, [("a.png", "image/png", png())])).start()
        started = time.monotonic()
        record = self.core.get_upload(made["upload_id"], wait_seconds=60)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((record["status"], record["wait"]["ended"]), ("complete", "finished"))

    def test_a_wait_that_ends_first_says_it_is_still_waiting(self):
        made, _ = self.link()
        record = self.core.get_upload(made["upload_id"], wait_seconds=1)
        self.assertEqual((record["status"], record["wait"]["ended"]), ("waiting", "wait_ended"))
        self.assertIn("not an error", record["wait_note"])

    def test_waiting_calls_per_client_are_limited(self):
        made, _ = self.link()
        with uploads.wait_slot("local"), uploads.wait_slot("local"):
            record = self.core.get_upload(made["upload_id"], wait_seconds=5)
        self.assertEqual(record["wait"]["ended"], "not_allowed")

    def test_a_wait_holds_no_workspace_read_until_it_ends(self):
        made, _ = self.link()
        reads = []
        original = self.core.store.read
        caller = threading.get_ident()  # the page server's own scheduled pass reads too, on its thread

        def read():
            if threading.get_ident() == caller:
                reads.append(time.monotonic())
            return original()

        with mock.patch.object(self.core.store, "read", read):
            started = time.monotonic()
            self.core.get_upload(made["upload_id"], wait_seconds=1)
        self.assertEqual(len(reads), 1)
        self.assertGreaterEqual(reads[0] - started, 0.9)

    def test_no_id_lists_recent_uploads(self):
        first, secret = self.link(title="Fictional first")
        self.request(secret, [("a.png", "image/png", png())])
        second, _ = self.link(title="Fictional second")
        listed = self.core.get_upload()["uploads"]
        self.assertEqual({row["upload_id"] for row in listed}, {first["upload_id"], second["upload_id"]})

    def test_tools_are_served_on_write_and_get_upload_on_read(self):
        write = gateway.build_server(self.root, True, False)
        read = gateway.build_server(self.root, False, False)
        self.assertTrue({"create_upload_link", "get_upload", "update_upload"} <= set(write._tool_manager._tools))
        self.assertIn("get_upload", read._tool_manager._tools)
        self.assertNotIn("create_upload_link", read._tool_manager._tools)
        description = write._tool_manager._tools["create_upload_link"].description
        for words in ("never invent one", "never guess", "Give the user the link first", "offer once"):
            self.assertIn(words, description)


class RemoteTests(UploadCase):
    def test_the_write_scope_makes_links_and_records_the_named_oauth_client(self):
        remote_gateway = gizmo_core.load("remote_gateway")
        servers = remote_gateway.build_servers(self.root)
        self.assertIn("create_upload_link", servers["gizmo.write"]._tool_manager._tools)
        self.assertNotIn("create_upload_link", servers["gizmo.read"]._tool_manager._tools)
        self.assertIn("get_upload", servers["gizmo.read"]._tool_manager._tools)
        names = remote_gateway.client_names(["client-fict-1=Phone assistant"], ["client-fict-1"])
        with self.assertRaises(ValueError):
            remote_gateway.client_names(["client-other=Anything"], ["client-fict-1"])
        provenance = gizmo_core.load("provenance")
        with mock.patch.dict(upload_tools.CLIENT_NAMES, names):
            token = provenance.CLIENT.set({"saved_by": "fictional-client 1.0", "oauth_client": "client-fict-1"})
            try:
                made = self.core.create_upload_link()
            finally:
                provenance.CLIENT.reset(token)
        record = self.core.get_upload(made["upload_id"])
        self.assertEqual((record["app"], record["oauth_client"]), ("Phone assistant", "client-fict-1"))


class PrivacyTests(UploadCase):
    def test_secret_positions_devices_and_file_names_reach_no_log_or_error(self):
        made, secret = self.link()
        files = [("Holiday-Secret-Name.jpg", "image/jpeg", jpeg(exif_block())),
                 ("Other-Private-Name.png", "image/jpeg", png())]
        self.request(secret, files)
        self.request(secret, files)  # refused: the link is used
        record = self.core.get_upload(made["upload_id"])
        logged = json.dumps(self.lines)
        errors = json.dumps([f.get("reason") for f in record["files"]])
        for leaked in (secret, "Holiday-Secret-Name", "Other-Private-Name", DEVICE_MAKE, DEVICE_MODEL, "33.86", "70.65"):
            self.assertNotIn(leaked, logged)
            self.assertNotIn(leaked, errors)
        self.assertTrue(any(line.get("outcome") == "refused" for line in self.lines))


if __name__ == "__main__":
    unittest.main()
