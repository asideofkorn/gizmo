"""Core 0.7.0: bulk capture of a whole file (DR-017 build step 2). All names are fictional."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from core import Core
import file_import
import fixtures
import gateway

CARDS = """BEGIN:VCARD
VERSION:3.0
FN:Maya Patel
N:Patel;Maya;;;
NICKNAME:May
EMAIL;TYPE=HOME:maya@example.invalid
TEL;TYPE=CELL:+1 (510) 555-0101
BDAY:1990-04-12
ADR;TYPE=HOME:;;12 Elm St;Oakland;CA;94610;USA
PHOTO;ENCODING=b;TYPE=JPEG:AAAABBBBCCCC
 DDDDEEEE
END:VCARD
BEGIN:VCARD
VERSION:3.0
FN:Alex Rivera
EMAIL:alex.r@example.invalid
BDAY:1988-09-02
END:VCARD
BEGIN:VCARD
VERSION:3.0
FN:Alex Rivera
EMAIL:arivera@work.example.invalid
ORG:Northwind
END:VCARD
BEGIN:VCARD
VERSION:4.0
KIND:org
FN:Bayside Dental
TEL:510-555-0199
END:VCARD
BEGIN:VCARD
VERSION:2.1
N:Okafor;Sam;;;
TEL;CELL:5105550142
END:VCARD
"""


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)


class Base(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "ws"
        self.root.mkdir()
        (self.root / ".gizmo-workspace").touch()
        git(self.root, "init", "-q")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")
        self.files = Path(temp.name) / "files"
        self.files.mkdir()
        self.core = Core(self.root, writable=True, file_roots=[self.files])

    def rev(self):
        return self.core.discover()["revision"]

    def capture(self, op="op-file-1", **args):
        args.setdefault("content", CARDS)
        args.setdefault("filename", "contacts.vcf")
        return self.core.capture_file(operation_id=op, expected_revision=self.rev(), **args)


class FormatTests(unittest.TestCase):
    def test_detects_formats(self):
        self.assertEqual(file_import.detect(CARDS, "contacts.vcf"), ("vcard", 5))
        self.assertEqual(file_import.detect("BEGIN:VCALENDAR\nBEGIN:VEVENT\nEND:VEVENT\nEND:VCALENDAR\n"),
                         ("icalendar", 1))
        self.assertEqual(file_import.detect("name,email\nA,a@x\nB,b@x\n", "people.csv"), ("csv", 2))
        self.assertEqual(file_import.detect('[{"a": 1}, {"a": 2}]', "x.json"), ("json", 2))
        self.assertEqual(file_import.detect("Just some notes.\nAnother line.", "notes.txt"), ("text", None))

    def test_reads_cards(self):
        cards = file_import.vcards(CARDS)
        self.assertEqual([c["label"] for c in cards],
                         ["Maya Patel", "Alex Rivera", "Alex Rivera", "Bayside Dental", "Sam Okafor"])
        maya = cards[0]
        self.assertEqual(maya["keys"], ["email:maya@example.invalid", "phone:15105550101"])
        self.assertEqual(maya["aliases"], ["May"])
        self.assertEqual(cards[3]["kind"], "organization")
        self.assertEqual(cards[4]["kind"], "person")

    def test_excerpt_omits_binary(self):
        maya = file_import.vcards(CARDS)[0]
        text = file_import.excerpt(CARDS, maya["lines"])
        self.assertIn("BDAY:1990-04-12", text)
        self.assertIn("PHOTO: (omitted)", text)
        self.assertNotIn("DDDD", text)


class CaptureTests(Base):
    def test_vcard_file_becomes_handles_with_keys_and_evidence(self):
        result = self.capture()["result"]
        self.assertEqual((result["format"], result["items"]), ("vcard", 5))
        self.assertEqual(result["extracted"]["entities"], 5)
        self.assertEqual(result["extracted"]["possible_duplicates"], 1)
        source = result["source_id"]
        found = self.core.resolve_entity("maya@example.invalid")
        self.assertEqual(found["status"], "one")
        self.assertEqual(self.core.resolve_entity("(510) 555-0142")["candidates"][0]["label"], "Sam Okafor")
        alexes = self.core.resolve_entity("Alex Rivera")["candidates"]
        self.assertEqual(len(alexes), 2)
        flagged = [a for a in alexes if a["possible_same_as"]]
        self.assertEqual(len(flagged), 1)
        view = next(m for m in self.core.get_context("Maya Patel birthday")["matches"] if m.get("kind") == "entity")
        self.assertEqual(view["label"], "Maya Patel")
        self.assertEqual(view["evidence"][0]["source_id"], source)
        self.assertIn("BDAY:1990-04-12", view["evidence"][0]["text"])
        self.assertNotIn("DDDD", json.dumps(view))

    def test_card_matching_an_existing_handle_is_flagged_not_merged(self):
        note = self.core.capture_input(operation_id="op-n", title="n", input_type="observation", content="Maya.",
                                       coverage="full", author="User", captured="2026-12-01", tags=["x"],
                                       expected_revision=self.rev())["result"]["source_id"]
        existing = self.core.capture_entity(operation_id="op-e", label="Maya", sources=[note],
                                            keys=["email:MAYA@example.invalid"], expected_revision=self.rev())
        existing = existing["result"]["entity_id"]
        self.capture()
        maya = [c for c in self.core.resolve_entity("maya@example.invalid")["candidates"]]
        self.assertEqual(len(maya), 2)
        imported = next(c for c in maya if c["entity_id"] != existing)
        self.assertEqual(imported["possible_same_as"][0]["entity_id"], existing)
        self.assertIn("key", imported["possible_same_as"][0]["reasons"])

    def test_retry_has_one_effect(self):
        first = self.capture()
        again = self.capture()
        self.assertEqual(first, again)
        self.assertEqual(len(self.core.resolve_entity("Alex Rivera")["candidates"]), 2)

    def test_other_formats_are_kept_and_searchable(self):
        result = self.capture(content="name,city\nJordan Lee,Berkeley\n", filename="friends.csv")["result"]
        self.assertEqual((result["format"], result["items"]), ("csv", 1))
        self.assertNotIn("extracted", result)
        self.assertIn("capture_observation", result["next_step"])
        self.assertEqual(self.core.resolve_entity("Jordan")["status"], "none")
        hits = self.core.get_context("Jordan Berkeley", domain="inputs")["matches"]
        self.assertEqual(hits[0]["source_id"], result["source_id"])

    def test_withdrawing_the_file_removes_its_handles(self):
        source = self.capture()["result"]["source_id"]
        out = self.core.withdraw_input(operation_id="op-w", source_id=source, reason="user asked",
                                       expected_revision=self.rev())["result"]
        self.assertEqual(len(out["dependents"]["entities"]), 5)
        self.assertEqual(self.core.resolve_entity("Maya")["status"], "none")
        self.assertEqual(self.core.store.purge_withdrawn()["verified_absent"], True)
        state = subprocess.run(["git", "-C", str(self.root), "log", "-p", "refs/heads/gizmo-core-state"],
                               capture_output=True, check=True).stdout.decode()
        self.assertNotIn("maya@example.invalid", state)


class PathTests(Base):
    def write(self, name, text=CARDS):
        path = self.files / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_reads_a_local_file_without_keeping_its_path(self):
        path = self.write("export/contacts.vcf")
        result = self.core.capture_file(operation_id="op-p", path=str(path), expected_revision=self.rev())["result"]
        self.assertEqual(result["extracted"]["entities"], 5)
        self.assertEqual(result["filename"], "contacts.vcf")
        log = subprocess.run(["git", "-C", str(self.root), "log", "-p", "refs/heads/gizmo-core-state"],
                             capture_output=True, check=True).stdout.decode()
        self.assertNotIn(str(self.files), log)

    def test_refuses_unsafe_paths(self):
        hidden = self.write(".secret/contacts.vcf")
        binary = self.write("app.sqlite", "x")
        outside = Path(self.root) / "notes.txt"
        outside.write_text("hello")
        link = self.files / "link.txt"
        os.symlink(outside, link)
        for path in (hidden, binary, outside, link, "relative.vcf", self.files / "missing.vcf"):
            with self.assertRaises((ValueError, PermissionError), msg=str(path)):
                self.core.capture_file(operation_id=f"op-{hash(str(path))}", path=str(path),
                                       expected_revision=self.rev())

    def test_path_needs_the_local_profile(self):
        path = self.write("contacts.vcf")
        remote = Core(self.root, writable=True)
        with self.assertRaisesRegex(PermissionError, "content"):
            remote.capture_file(operation_id="op-r", path=str(path), expected_revision=self.rev())

    def test_exactly_one_of_content_or_path(self):
        with self.assertRaises(ValueError):
            self.core.capture_file(operation_id="op-x", expected_revision=self.rev())
        with self.assertRaises(ValueError):
            self.core.capture_file(operation_id="op-y", content="x", path=str(self.write("a.txt")),
                                   expected_revision=self.rev())


class GatewayTests(unittest.TestCase):
    def test_json_file_sent_as_an_object_is_kept_as_json_text(self):
        with TemporaryDirectory() as temp:
            root = fixtures.synthetic_workspace(Path(temp) / "ws", "fictional")
            server = gateway.build_server(root, True, False)
            call = lambda tool, args: asyncio.run(server.call_tool(tool, args))[1]
            data = {"people": [{"name": "Jordan Lee", "city": "Berkeley"}, {"name": "Ana Cruz"}]}
            result = call("capture_file", {"operation_id": "op-json-1", "content": data, "filename": "people.json",
                                           "expected_revision": call("discover", {})["revision"]})["result"]
            self.assertEqual(result["format"], "json")
            hits = call("get_context", {"query": "Jordan Berkeley", "domain": "inputs"})["matches"]
            self.assertEqual(hits[0]["source_id"], result["source_id"])
            listed = call("capture_file", {"operation_id": "op-json-2", "content": data["people"],
                                           "expected_revision": call("discover", {})["revision"]})["result"]
            self.assertEqual((listed["format"], listed["items"]), ("json", 2))

    def test_tool_is_described_for_writers(self):
        text = gateway.DESCRIPTIONS["capture_file"]
        self.assertIn("path", text)
        self.assertIn("possible_same_as", text)
        self.assertNotIn("capture_file", gateway.READS)


if __name__ == "__main__":
    unittest.main()
