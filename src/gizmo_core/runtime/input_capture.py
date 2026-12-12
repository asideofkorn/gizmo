"""Describe what a stored input actually retains, including legacy captures."""
import hashlib
import re
from typing import Annotated, Literal

from pydantic import BeforeValidator


CaptureKind = Literal["reference", "excerpt", "summary", "user_description", "retained_text", "original_media", "transcribed"]


def _capture_kind(value):
    # capture_input saves full text as coverage "full", and apps often ask for that same word (or
    # "retained text") when checking coverage; read it as the kind Gizmo reports. Others still must match.
    if not isinstance(value, str):
        return value
    word = re.sub(r"[\s-]+", "_", value.strip().lower())
    return "retained_text" if word == "full" else word


RequestedCapture = Annotated[CaptureKind | None, BeforeValidator(_capture_kind)]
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


def describe(row, content, requested=None):
    actual = kind(row, content)
    result = {**row, "capture_kind": actual}
    if requested is not None:
        result["requested_capture"] = requested
        result["satisfies_requested_capture"] = actual == requested
    return result
