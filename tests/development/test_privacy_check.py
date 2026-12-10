"""The privacy check finds personal data and secrets without echoing them."""
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import privacy_check


class PrivacyCheckTests(unittest.TestCase):
    def scan(self, files, terms=(), allow=None):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for name, data in files.items():
                (root / name).write_bytes(data if isinstance(data, bytes) else data.encode())
            return privacy_check.scan(list(files), root=root, terms=privacy_check.term_patterns(terms),
                                      allow=allow or {})

    def test_generic_rules(self):
        found = self.scan({"a.md": "mail me@real-domain.org\nok@example.invalid\n/Users/realname/x\n"
                                   "/Users/someone/x\n10.1.2.3 and 127.0.0.1\n"})
        self.assertEqual([(f["line"], f["rule"]) for f in found], [(1, "email"), (3, "local-path"), (5, "ip-address")])

    def test_loopback_unspecified_and_documentation_addresses_are_allowed(self):
        harmless = "127.0.0.1 127.0.0.2 0.0.0.0 192.0.2.10 198.51.100.7 203.0.113.255\n"
        self.assertEqual(self.scan({"a.py": harmless}), [])
        found = self.scan({"a.py": "10.0.0.5\n192.0.3.1\n172.16.4.2\n8.8.8.8\n999.1.1.1\n"})
        self.assertEqual([f["line"] for f in found], [1, 2, 3, 4, 5])

    def test_private_terms_match_phrases_loosely_and_names_exactly(self):
        found = self.scan({"a.md": "Fictional  Place Name\nfictional place name\nQuillon\nquillon\n"},
                          terms=["Fictional Place Name", "Quillon", "# a comment"])
        self.assertEqual([f["line"] for f in found], [1, 2, 3])

    def test_binaries_need_a_reviewed_digest_and_rules_can_be_allowed_per_file(self):
        blob = b"\xff\xfe\x00binary"
        self.assertEqual(self.scan({"b.bin": blob})[0]["rule"], "unreviewed-binary")
        allow = {"binaries": {"b.bin": hashlib.sha256(blob).hexdigest()},
                 "rules": {"t.py": ["secret"]}}
        fake = "token = 'ghp_" + "a" * 30 + "'\n"
        self.assertEqual(self.scan({"b.bin": blob, "t.py": fake}, allow=allow), [])

    def test_findings_never_include_the_matched_text(self):
        found = self.scan({"a.md": "Quillon"}, terms=["Quillon"])
        self.assertNotIn("Quillon", repr(found))


if __name__ == "__main__":
    unittest.main()
