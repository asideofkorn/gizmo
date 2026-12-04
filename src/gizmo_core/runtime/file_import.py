"""Bulk capture of a whole file (DR-017 build step 2).

A client hands Core a file, such as a contacts export, and Core decides what to do with it: keep it
verbatim, recognise the format, and extract what a format states explicitly. vCards state who each card
is about and how to tell them apart (emails, phones), so each card becomes an entity handle with its
identity keys and the card's own lines as evidence. Nothing is merged: a card that looks like an existing
handle, or like another card in the same file, is kept and flagged in possible_same_as.

Formats Core doesn't extract yet are still kept and searchable. Parsing here is about file formats, not
domains: no person model or schema lives in this module.
"""
import csv
import io
import json
from pathlib import Path
import quopri
import re

FORMATS = ("vcard", "icalendar", "csv", "json", "text")
EXTENSIONS = {".vcf", ".vcard", ".csv", ".tsv", ".ics", ".txt", ".md", ".json"}
MAX_FILE_BYTES = 20 * 1024 * 1024
EXCERPT_CHARS = 1500
EXAMPLES = 10
# Properties whose values are binary or bulky; they stay in the verbatim file but not in excerpts.
_BULKY = {"PHOTO", "LOGO", "SOUND", "KEY"}
_PROPERTY = re.compile(r"^(?:[A-Za-z0-9-]+\.)?([A-Za-z0-9-]+)((?:;[^:]*)?):(.*)$")


def detect(text, filename=None):
    """Return (format, item_count). item_count is None when the format has no natural items."""
    head = text.lstrip("﻿ \t\r\n")[:64].upper()
    if head.startswith("BEGIN:VCARD"):
        return "vcard", len(re.findall(r"(?im)^BEGIN:VCARD\s*$", text))
    if head.startswith("BEGIN:VCALENDAR"):
        return "icalendar", len(re.findall(r"(?im)^BEGIN:VEVENT\s*$", text))
    suffix = Path(filename or "").suffix.casefold()
    if suffix == ".json" or head[:1] in "[{":
        try:
            data = json.loads(text)
        except ValueError:
            pass
        else:
            return "json", len(data) if isinstance(data, (list, dict)) else None
    if suffix in (".csv", ".tsv") or _tabular(text):
        rows = [row for row in csv.reader(io.StringIO(text), delimiter="\t" if suffix == ".tsv" else ",") if row]
        return "csv", max(len(rows) - 1, 0)
    return "text", None


def _tabular(text):
    lines = [line for line in text.splitlines()[:20] if line.strip()]
    if len(lines) < 2:
        return False
    counts = {line.count(",") for line in lines}
    return len(counts) == 1 and counts.pop() > 0


def _unfold(text):
    """Logical vCard lines as (first physical line number, text), with folded continuations joined."""
    lines = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1][1] += raw[1:]
        elif raw.endswith("=") and lines and lines[-1][1].endswith("=") and "QUOTED-PRINTABLE" in lines[-1][1].upper():
            lines[-1][1] = lines[-1][1][:-1] + raw
        else:
            lines.append([number, raw])
    return lines


def _value(params, value):
    if "QUOTED-PRINTABLE" in params.upper():
        value = quopri.decodestring(value.rstrip("=").encode()).decode("utf-8", "replace")
    return re.sub(r"\\([,;\\nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value).strip()


def _parts(value):
    return [p.replace("\\;", ";").strip() for p in re.split(r"(?<!\\);", value)]


def vcards(text):
    """One dict per card: label, kind, aliases, keys and the card's physical line range."""
    cards, current = [], None
    lines = _unfold(text)
    for index, (number, line) in enumerate(lines):
        match = _PROPERTY.match(line.strip())
        if not match:
            continue
        name, params, raw = match.group(1).upper(), match.group(2), match.group(3)
        if name == "BEGIN" and raw.strip().upper() == "VCARD":
            current = {"start": number, "props": []}
            continue
        if current is None:
            continue
        if name == "END" and raw.strip().upper() == "VCARD":
            current["end"] = number
            cards.append(_card(current))
            current = None
            continue
        current["props"].append((name, params, raw))
    return [card for card in cards if card]


def _card(raw):
    values = {}
    for name, params, value in raw["props"]:
        values.setdefault(name, []).append((params, value))

    def first(name):
        return _value(*values[name][0]) if name in values else ""

    full = first("FN")
    n = _parts(values["N"][0][1]) if "N" in values else []
    family, given = (n + ["", ""])[:2]
    structured = " ".join(p for p in (given, family) if p)
    org = _parts(first("ORG"))[0] if "ORG" in values else ""
    keys = []
    for params, value in values.get("EMAIL", []):
        email = _value(params, value)
        if "@" in email:
            keys.append("email:" + email)
    for params, value in values.get("TEL", []):
        digits = re.sub(r"\D", "", _value(params, value))
        if len(digits) >= 7:
            keys.append("phone:" + digits)
    kind_hint = first("KIND").casefold() or first("X-ABSHOWAS").casefold()
    kind = {"org": "organization", "company": "organization", "group": "group",
            "location": "place"}.get(kind_hint, "person")
    label = full or structured or (org if kind != "person" or not keys else "") or org
    if not label:
        label = keys[0].partition(":")[2] if keys else ""
    if not label:
        return None
    aliases = []
    for alias in [structured, *(_value(p, v) for p, v in values.get("NICKNAME", []))]:
        for name in alias.split(",") if alias != structured else [alias]:
            name = name.strip()
            if name and name.casefold() != label.casefold() and name not in aliases:
                aliases.append(name)
    return {"label": label, "kind": kind, "aliases": aliases, "keys": keys,
            "lines": [raw["start"], raw.get("end", raw["start"])]}


def excerpt(body, lines):
    """The card's own lines, verbatim, without bulky binary properties."""
    rows = body.splitlines()[lines[0] - 1:lines[1]]
    kept, skipping = [], False
    for row in rows:
        if row[:1] in (" ", "\t"):
            if not skipping:
                kept.append(row)
            continue
        match = _PROPERTY.match(row.strip())
        skipping = bool(match and match.group(1).upper() in _BULKY)
        kept.append(f"{match.group(1)}: (omitted)" if skipping else row)
    text = "\n".join(kept)
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS] + "…"


def body_of(raw):
    """The verbatim content of a stored input, without Core's metadata header."""
    text = raw.decode("utf-8")
    if text.startswith("---\n"):
        end = text.find("\n---\n", 3)
        if end != -1:
            return text[end + 5:]
    return text
