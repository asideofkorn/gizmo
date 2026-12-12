"""Bounded validation of original document files kept beside their input record.

Core keeps a document's bytes exactly as sent, in the same private originals folder as images,
and never parses or renders them: it checks only that they are a whole PDF of a bounded size.
"""
import hashlib
import re

from image_capture import MAX_BYTES

PDF = "application/pdf"
MIME_TYPES = {PDF}
EXTENSIONS = {".pdf": PDF}
_HEADER = re.compile(rb"%PDF-[12]\.\d")
# A PDF ends with %%EOF; writers may add a line ending or a little padding after it.
_TAIL = 1024


def is_document(raw=None, filename=None):
    """Whether a file is a document Core keeps as original bytes, by its name or its first bytes."""
    if filename and any(filename.casefold().endswith(suffix) for suffix in EXTENSIONS):
        return True
    return raw is not None and raw[:5] == b"%PDF-"


def inspect(raw):
    """Describe a complete PDF, or refuse bytes that are not one."""
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError(f"A document must contain 1–{MAX_BYTES} bytes (20 MiB).")
    if not _HEADER.match(raw[:8]):
        raise ValueError("Core keeps PDF documents only, and these bytes don't start with a PDF header.")
    if b"%%EOF" not in raw[-_TAIL:]:
        raise ValueError("The PDF is incomplete: it has no end-of-file marker. Send the whole file.")
    return {"mime_type": PDF, "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)}
