"""Describe what a stored input actually retains, including legacy captures."""
import hashlib
import re
from typing import Literal


CaptureKind = Literal["reference", "excerpt", "summary", "user_description", "retained_text", "original_media", "transcribed"]
_WEB_LINK = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_MARKDOWN_LINK = re.compile(r"\[[^\]\n]*\]\((https?://[^\s<>]+)\)", re.IGNORECASE)
_LINK_TOKEN = re.compile(r"\[[^\]\n]*\]\(https?://[^\s<>]+\)|<https?://[^\s<>]+>|https?://[^\s<>]+",
                         re.IGNORECASE)
_LIST_MARKER = re.compile(r"^(?:[-*+]|\d+[.)])\s+")


def link_only(content):
    body = content.strip()
    if match := _MARKDOWN_LINK.fullmatch(body):
        return match.group(1)
    link = body[1:-1] if body.startswith("<") and body.endswith(">") else body
    return link if _WEB_LINK.fullmatch(link) else None


def _reference_line(line):
    text = _LIST_MARKER.sub("", line.strip(), count=1)
    remainder, links = _LINK_TOKEN.subn("", text)
    return links > 0 and not remainder.strip(" \t,;|")


def original(row):
    """The receipt (MIME type, SHA-256, size) of the original bytes an input keeps: an image, a document or a video."""
    return row.get("original_image") or row.get("original_file")


def kind(row, content):
    if row.get("capture_kind") == "original_media":
        return "original_media"
    lines = [line for line in content.splitlines() if line.strip()]
    if lines and all(_reference_line(line) for line in lines):
        return "reference"
    coverage = row["coverage"]
    return "retained_text" if coverage == "full" else coverage


def input_body(state, row):
    raw = state.read_bytes(row["path"])
    _, delimiter, body = raw.partition(b"\n---\n")
    if not delimiter or hashlib.sha256(body).hexdigest() != row["content_sha256"]:
        raise ValueError("Raw input differs from captured evidence.")
    return body.decode("utf-8")


def describe(row, content, requested=None, state=None):
    actual = kind(row, content)
    import source_trust
    result = {**{k: v for k, v in row.items() if k not in ("trust", "trust_recorded", "provenance", "trust_raises")},
              "capture_kind": actual, **source_trust.shown(row, state)}
    if requested is not None:
        result["requested_capture"] = requested
        result["satisfies_requested_capture"] = actual == requested
    return result
