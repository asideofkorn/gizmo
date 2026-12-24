"""The upload page receives what browsers send.

The files in upload_requests/ are requests exactly as two browser engines sent them: each was recorded, byte for
byte, from a headless browser that opened the real upload page of a throwaway workspace, chose fictional files
and pressed Upload. Engines: Chromium 161 (Blink) and WebKit 27.2, driven with Playwright; no Gecko capture.
Each test sends a recorded request to a running page server, changing only the link's secret in it. In the
files the recorded secret (of a link in a workspace that no longer exists) is replaced by a placeholder of the
same length; no other byte differs from what the browser sent. Everything in them is invented: the file names,
the generated images and PDF, and the text typed on the page. Those that are not UTF-8 text are listed one by
one, by SHA-256, in tools/privacy-allow.json.
"""
import re
import socket
import unittest
from pathlib import Path

import gizmo_core
from test_upload_links import UploadCase

uploads = gizmo_core.load("uploads")
upload_server = gizmo_core.load("upload_server")

RECORDED = Path(__file__).parent / "upload_requests"
ENGINES = ("chromium", "webkit")
PHOTOS = [f"photo-{n:02d}.jpg" for n in range(1, 12)]
# scenario: (status, the names of the files saved, in order)
EXPECTED = {
    "one": (200, PHOTOS[:1]),
    "nine": (200, PHOTOS[:9]),
    "ten": (200, PHOTOS[:10]),
    "eleven": (413, []),
    "nine-and-camera": (200, PHOTOS[:9] + ["camera.jpg"]),
    "ten-and-camera": (413, []),
    "camera-only": (200, ["camera.jpg"]),
    "pdf": (200, ["statement.pdf"]),
    "quote-in-name": (200, ['kitchen "before".jpg']),
    "non-ascii-name": (200, ["fa\u00e7ade \u5317\u5074.jpg"]),
    "nothing-chosen": (200, []),
}


def recorded(engine, scenario):
    return (RECORDED / f"{engine}-{scenario}.http").read_bytes()


class BrowserRequestTests(UploadCase):
    def send(self, raw, secret):
        """Send a recorded request to this test's link: the same bytes, with the recorded link's secret replaced
        by this link's (they have the same length, so every other byte, the Content-Length included, stands)."""
        old = re.match(rb"POST /u/([A-Za-z0-9_-]+) HTTP/1\.1\r\n", raw).group(1)
        self.assertEqual(len(old), len(secret))
        with socket.create_connection(self.server.server_address, timeout=30) as connection:
            connection.sendall(raw.replace(old, secret.encode()))
            answer = b""
            while True:
                chunk = connection.recv(65536)
                if not chunk:
                    break
                answer += chunk
        head, _, page = answer.partition(b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), page.decode()

    def names(self, upload_id):
        return [entry.get("original_filename") for entry in self.core.get_upload(upload_id)["files"]]

    def test_a_recorded_request_is_whole(self):
        for path in sorted(RECORDED.glob("*.http")):
            with self.subTest(request=path.name):
                head, _, body = path.read_bytes().partition(b"\r\n\r\n")
                length = re.search(rb"(?im)^Content-Length: (\d+)\r?$", head)
                self.assertEqual(int(length.group(1)), len(body))
        self.assertEqual(len(list(RECORDED.glob("*.http"))), len(ENGINES) * (len(EXPECTED) + 3))

    def test_a_browser_sends_an_unused_file_input_as_an_empty_part(self):
        # The page has two file inputs. This is the part that made ten files count as eleven.
        for engine in ENGINES:
            with self.subTest(engine=engine):
                self.assertIn(b'name="files"; filename=""\r\nContent-Type: application/octet-stream\r\n\r\n\r\n',
                              recorded(engine, "ten"))
                self.assertEqual(recorded(engine, "nothing-chosen").count(b'filename=""'), 2)

    def test_each_recorded_submission_gets_the_answer_the_page_promises(self):
        for engine in ENGINES:
            for scenario, (status, saved) in EXPECTED.items():
                with self.subTest(engine=engine, scenario=scenario):
                    made, secret = self.link(title="Fixture capture")
                    answered, page = self.send(recorded(engine, scenario), secret)
                    self.assertEqual(answered, status, page)
                    if saved:
                        self.assertEqual(self.names(made["upload_id"]), saved)
                        self.assertIn(f"{len(saved)} of {len(saved)} saved", page)
                    else:
                        self.assertEqual(self.core.get_upload(made["upload_id"])["saved"], 0)
                    if status == 413:
                        self.assertIn("at most 10 files", page)
                        self.assertEqual(self.request(secret)[0], 200)  # nothing was saved: the link is still open

    def test_what_was_typed_on_the_page_arrives_as_typed(self):
        for engine in ENGINES:
            with self.subTest(engine=engine):
                made, secret = self.link()
                self.assertEqual(self.send(recorded(engine, "non-ascii-name"), secret)[0], 200)
                found = self.core.get_upload(made["upload_id"])
                self.assertEqual(found["why"], "Renovation \u201cbefore\u201d photos")
                self.assertEqual(found["note"], "Caf\u00e9 receipts \u2014 \u5317\u5074")

    def test_a_backslash_in_a_name_is_read_as_a_path_separator(self):
        # Some browsers on Windows once sent a whole path; only the last part is kept, here as there.
        for engine in ENGINES:
            with self.subTest(engine=engine):
                made, secret = self.link()
                self.assertIn(rb'filename="back\slash;semi.jpg"', recorded(engine, "backslash-in-name"))
                self.assertEqual(self.send(recorded(engine, "backslash-in-name"), secret)[0], 200)
                self.assertEqual(self.names(made["upload_id"]), ["slash;semi.jpg"])

    def test_a_used_link_refuses_a_second_submission_from_a_page_opened_earlier(self):
        for engine in ENGINES:
            with self.subTest(engine=engine):
                made, secret = self.link()
                self.assertEqual(self.send(recorded(engine, "second-submit"), secret)[0], 200)
                status, page = self.send(recorded(engine, "second-submit-2"), secret)
                self.assertEqual(status, 404)
                self.assertEqual(self.names(made["upload_id"]), PHOTOS[:1])


class DispositionTests(unittest.TestCase):
    """Shapes no recorded request has. These are written by hand from what the browsers document, not captured."""

    def parse(self, disposition, content=b"x"):
        body = (b"--b\r\nContent-Disposition: " + disposition.encode() + b"\r\nContent-Type: image/jpeg\r\n\r\n"
                + content + b"\r\n--b--\r\n")
        return upload_server.parse_multipart("multipart/form-data; boundary=b", body)

    def test_a_quote_escaped_with_a_backslash_is_a_quote(self):
        self.assertEqual(self.parse(r'form-data; name="files"; filename="kitchen \"before\".jpg"')[1][0][0],
                         'kitchen "before".jpg')

    def test_a_line_break_in_a_name_becomes_a_space(self):
        self.assertEqual(self.parse('form-data; name="files"; filename="two%0D%0Alines.jpg"')[1][0][0],
                         "two  lines.jpg")

    def test_another_order_of_parameters_is_still_read(self):
        fields, files = self.parse('form-data; filename="plain.jpg"; name="files"')
        self.assertEqual(files[0][0], "plain.jpg")

    def test_an_eleventh_real_file_is_refused_and_an_eleventh_empty_part_is_not(self):
        part = lambda name, content: (b"--b\r\nContent-Disposition: form-data; name=\"files\"; filename=\"" + name
                                      + b"\"\r\nContent-Type: application/octet-stream\r\n\r\n" + content + b"\r\n")
        ten = b"".join(part(b"f%d.jpg" % n, b"x") for n in range(10))
        kind = "multipart/form-data; boundary=b"
        self.assertEqual(len(upload_server.parse_multipart(kind, ten + part(b"", b"") + b"--b--\r\n")[1]), 10)
        for extra in (part(b"f11.jpg", b"x"), part(b"f11.jpg", b""), part(b"", b"x")):
            with self.assertRaises(upload_server.TooManyParts):
                upload_server.parse_multipart(kind, ten + extra + b"--b--\r\n")


if __name__ == "__main__":
    unittest.main()
