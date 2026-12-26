"""Bounded validation of original document and video files kept beside their input record.

Core keeps the bytes exactly as sent, in the same private originals folder as images, and never renders
them: it checks only that they are a whole PDF, MP4 or MOV of a bounded size. A PDF is never parsed; for a
video, video_capture reads what the container declares.
"""
import hashlib
import re

from image_capture import MAX_BYTES
import video_capture

PDF = "application/pdf"
EXTENSIONS = {".pdf": PDF, **video_capture.EXTENSIONS}
MIME_TYPES = set(EXTENSIONS.values())
FORMATS = {mime: suffix[1:] for suffix, mime in EXTENSIONS.items()}
_HEADER = re.compile(rb"%PDF-[12]\.\d")
# A PDF ends with %%EOF; writers may add a line ending or a little padding after it.
_TAIL = 1024


def named_type(filename):
    """The MIME type a file's name promises, or None when its extension is not one kept here."""
    return next((mime for suffix, mime in EXTENSIONS.items() if filename.casefold().endswith(suffix)), None)


def is_document(raw=None, filename=None):
    """Whether a file is one Core keeps as original bytes, by its name or its first bytes."""
    if filename and named_type(filename):
        return True
    return raw is not None and (raw[:5] == b"%PDF-" or video_capture.is_container(raw))


def _pdf(raw):
    if not _HEADER.match(raw[:8]):
        raise ValueError("Core keeps PDF, MP4 and MOV files only, and these bytes don't start with a PDF header "
                         "or a video's file type (ftyp) box.")
    if b"%%EOF" not in raw[-_TAIL:]:
        raise ValueError("The PDF is incomplete: it has no end-of-file marker. Send the whole file.")
    return {"mime_type": PDF}


def inspect(raw, *filenames):
    """Describe a complete PDF, MP4 or MOV, or refuse bytes that are not one or that contradict a file name."""
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError(f"A document or video must contain 1–{MAX_BYTES} bytes (20 MiB).")
    promised = {mime for name in filenames if isinstance(name, str) and (mime := named_type(name))}
    is_video = raw[:5] != b"%PDF-" and (video_capture.is_container(raw) or promised & {video_capture.MP4,
                                                                                       video_capture.MOV})
    found = video_capture.inspect(raw) if is_video else _pdf(raw)
    if promised - {found["mime_type"]}:
        raise ValueError(f"The file's content ({found['mime_type']}) doesn't match its name's extension. Send it "
                         "with the right extension.")
    return {"mime_type": found.pop("mime_type"), "sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw), **found}
