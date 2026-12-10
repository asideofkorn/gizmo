#!/usr/bin/env python3
"""Fail if tracked files contain personal data, secrets or unreviewed binaries.

  python tools/privacy_check.py            scan every file Git tracks
  python tools/privacy_check.py PATH ...   scan only these files

CI runs the generic rules: non-example email addresses, credential shapes, IP addresses
other than loopback, 0.0.0.0 and the RFC 5737 documentation ranges, home-directory paths and
tailnet host names. Locally, set
GIZMO_PRIVATE_TERMS to a file outside the repository with one private name or phrase per
line (people, places, employers, projects); a phrase matches ignoring case and spacing, a
single capitalized word matches exactly. Findings report file, line and rule only, never
the matched text, so the output is safe to share. tools/privacy-allow.json lists reviewed
binary files by SHA-256 and reviewed per-file rule exceptions (for example the fake
credentials the log scrubber's tests use).
"""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
ALLOW = ROOT / "tools" / "privacy-allow.json"
PATTERNS = {
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b"),
    "secret": re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}|sk-[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|"
                         r"github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[abposr]-[A-Za-z0-9-]{10,}|"
                         r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "ip-address": re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    "local-path": re.compile(r"/(?:Users|home)/(?!runner\b|example\b|user\b|you\b|someone\b)[A-Za-z0-9._-]+|\b[A-Za-z0-9-]+\.ts\.net\b"),
}
ALLOWED_EMAIL_DOMAINS = ("example.invalid", "example.com", "example.org", "example.net", "anthropic.com")
# Addresses that can never point at someone's machine: loopback, unspecified, and the ranges RFC 5737 reserves
# for documentation and examples (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24).
DOCUMENTATION_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24"))
# The scanner's own sources name these rules; skip only those files' rule definitions.
SELF = {"tools/privacy_check.py", "tests/development/test_privacy_check.py"}


def harmless_address(text):
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False  # not a valid address, such as 999.1.1.1: still flagged, as before
    return address.is_loopback or address.is_unspecified or any(address in n for n in DOCUMENTATION_NETWORKS)


def term_patterns(lines):
    singles, phrases = set(), set()
    for raw in lines:
        term = " ".join(raw.split())
        if not term or term.startswith("#"):
            continue
        (phrases if " " in term else singles).add(term)
    def alternation(items):
        return "|".join(r"\s+".join(map(re.escape, t.split())) for t in sorted(items, key=len, reverse=True))
    out = []
    if singles:
        out.append(re.compile(r"\b(?:" + alternation(singles) + r")\b"))
    if phrases:
        out.append(re.compile(r"(?i)\b(?:" + alternation(phrases) + r")\b"))
    return out


def tracked(root=ROOT):
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True)
    return [p for p in out.stdout.decode().split("\0") if p]


def scan(paths, root=ROOT, terms=(), allow=None):
    allow = allow if allow is not None else (json.loads(ALLOW.read_text()) if ALLOW.exists() else {})
    allowed_binaries, allowed_rules = allow.get("binaries", {}), allow.get("rules", {})
    findings = []
    for rel in sorted(paths):
        path = root / rel
        if not path.is_file() or path.is_symlink():
            continue
        data = path.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            if allowed_binaries.get(rel) != hashlib.sha256(data).hexdigest():
                findings.append({"file": rel, "line": 0, "rule": "unreviewed-binary"})
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if rel not in SELF:
                for rule, pattern in PATTERNS.items():
                    if rule in allowed_rules.get(rel, ()):
                        continue
                    for match in pattern.finditer(line):
                        if rule == "email" and match.group(1).casefold().endswith(ALLOWED_EMAIL_DOMAINS):
                            continue
                        if rule == "ip-address" and harmless_address(match.group()):
                            continue
                        findings.append({"file": rel, "line": number, "rule": rule})
            if any(p.search(line) for p in terms):
                findings.append({"file": rel, "line": number, "rule": "private-term"})
    return findings


def main(argv):
    terms_file = os.environ.get("GIZMO_PRIVATE_TERMS")
    terms = term_patterns(Path(terms_file).read_text().splitlines()) if terms_file else []
    paths = argv or tracked()
    findings = scan(paths, terms=terms)
    for f in findings:
        print(f"{f['file']}:{f['line']}: {f['rule']}")
    print(json.dumps({"files": len(paths), "findings": len(findings),
                      "private_terms": "used" if terms_file else "not configured"}))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
