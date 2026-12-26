"""Bounded validation of original MP4 and MOV files kept beside their input record.

Core keeps a video's bytes exactly as sent and never decodes, plays or transcribes them. It checks that they
are a whole MP4 or MOV container, and reads the duration and picture size the container declares. The file is
untrusted: only box headers and a few fixed-size fields are read, and a declared value that can't be read is
left out, never guessed.
"""
from itertools import islice

from image_capture import _boxes

MP4 = "video/mp4"
MOV = "video/quicktime"
EXTENSIONS = {".mp4": MP4, ".mov": MOV}
# The major brand decides the format, as for HEIF: image (HEIC, AVIF) and audio (M4A) files list the general
# MP4 brands among their compatible ones.
_MOV_BRANDS = {b"qt  "}
_MP4_BRANDS = {b"isom", *(b"iso%c" % digit for digit in b"23456789"), b"mp41", b"mp42", b"mp71", b"avc1", b"M4V ",
               b"M4VH", b"M4VP", b"MSNV", b"XAVC", b"dash", b"cmfc", b"cmf2", b"f4v "}
MAX_BOXES = 100_000  # a fragmented file has a few boxes per fragment; more than this is refused or left unread
MAX_SECONDS = 30 * 24 * 3600  # a longer declared duration is not believable in a file this small


def is_container(raw):
    """Whether bytes start as an ISO media file does. The size's first byte is 0, so prose never matches."""
    return raw[:1] == b"\0" and raw[4:8] == b"ftyp"


def _children(raw, start, end):
    boxes = list(islice(_boxes(raw, start, end), MAX_BOXES + 1))
    if len(boxes) > MAX_BOXES:
        raise ValueError("too many boxes")
    return boxes


def _number(raw, start, size, end):
    if start + size > end:
        raise ValueError("short box")
    return int.from_bytes(raw[start:start + size], "big")


def _version(raw, start, end):
    version = _number(raw, start, 1, end)
    if version > 1:
        raise ValueError("unknown box version")
    return version


def _seconds(raw, start, end):
    """The movie header's duration, or None when it states none."""
    if _version(raw, start, end):
        scale, duration, unknown = _number(raw, start + 20, 4, end), _number(raw, start + 24, 8, end), 2 ** 64 - 1
    else:
        scale, duration, unknown = _number(raw, start + 12, 4, end), _number(raw, start + 16, 4, end), 2 ** 32 - 1
    if not scale or not duration or duration == unknown or duration > MAX_SECONDS * scale:
        return None
    return round(duration / scale, 3) or None


def _picture(raw, start, end):
    """A track header's (width, height) as shown: a quarter-turn matrix, as phones write, swaps them."""
    matrix = start + (52 if _version(raw, start, end) else 40)
    a, b, c, d = (_number(raw, matrix + offset, 4, end) for offset in (0, 4, 12, 16))
    width, height = (_number(raw, matrix + offset, 4, end) >> 16 for offset in (36, 40))
    return (height, width) if b and c and not a and not d else (width, height)


def _handler(raw, start, end):
    """A track's kind (vide, soun, ...), from its media handler."""
    for kind, inner, stop in _children(raw, start, end):
        if kind == b"mdia":
            for child, first, last in _children(raw, inner, stop):
                if child == b"hdlr" and first + 12 <= last:
                    return raw[first + 8:first + 12]
    raise ValueError("no media handler")


def _declared(raw, start, end):
    """(what the movie box declares, whether it certainly has no video track)."""
    try:
        boxes = _children(raw, start, end)
    except ValueError:
        return {}, False
    found, sizes, kinds, unread = {}, [], [], False
    for kind, inner, stop in boxes:
        try:
            if kind == b"mvhd" and (seconds := _seconds(raw, inner, stop)):
                found["duration_seconds"] = seconds
            elif kind == b"trak":
                kinds.append(_handler(raw, inner, stop))
                if kinds[-1] == b"vide":
                    sizes += [_picture(raw, first, last) for child, first, last in _children(raw, inner, stop)
                              if child == b"tkhd"]
        except ValueError:
            unread = unread or kind == b"trak"
    sizes = [size for size in sizes if all(size)]
    if sizes:
        found["width"], found["height"] = max(sizes, key=lambda size: size[0] * size[1])
    return found, bool(kinds) and not unread and b"vide" not in kinds


def inspect(raw):
    """The MIME type of a complete MP4 or MOV and what its container declares, or refuse other bytes."""
    if not is_container(raw):
        raise ValueError("The file is not an MP4 or MOV video: it doesn't start with a file type (ftyp) box.")
    try:
        boxes = _children(raw, 0, len(raw))
    except ValueError as exc:
        raise ValueError(f"The video is incomplete or malformed ({exc}). Send the whole file.") from None
    _, start, end = boxes[0]
    brand = raw[start:min(start + 4, end)]
    mime_type = MOV if brand in _MOV_BRANDS else MP4 if brand in _MP4_BRANDS else None
    if mime_type is None:
        raise ValueError("Core keeps MP4 and MOV videos only, and this file's type (ftyp brand) is neither. Save "
                         "an image such as HEIC with capture_image.")
    movies = [(start, end) for kind, start, end in boxes if kind == b"moov"]
    if len(movies) != 1 or not any(kind == b"mdat" and end > start for kind, start, end in boxes):
        raise ValueError("The video is incomplete or malformed: it needs one movie (moov) box and media data "
                         "(mdat). Send the whole file.")
    found, no_video = _declared(raw, *movies[0])
    if no_video:
        raise ValueError("The file has no video track, and Core doesn't keep audio files.")
    return {"mime_type": mime_type, **found}
