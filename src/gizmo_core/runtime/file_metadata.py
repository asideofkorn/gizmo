"""Metadata a photo or document holds about itself, read from its own bytes.

What a file says about itself is evidence, not proof: dates, positions and device names can be wrong or
edited. It is kept under file_metadata, apart from what the person said. Every field is left out when the
file doesn't hold it, and unreadable or malformed metadata is left out rather than failing a save. Reading
is bounded: only the EXIF block (at most MAX_EXIF bytes) is parsed, never the image data.

PDFs: reading the document information dictionary needs a PDF parser that runs on untrusted files, which
Core doesn't add, so a PDF's title, author and dates are left out.
"""
from datetime import datetime
from io import BytesIO
from math import isfinite
import re

from PIL import Image

MAX_EXIF = 256 * 1024
GUESS_NOTE = ("A guess from the file's own metadata and name, not proof. The person can correct it with "
              "update_upload.")
EVIDENCE_NOTE = "Read from the file's own bytes: evidence about the file, not proof. Dates, positions and devices can be wrong or edited."
_EXIF_IFD, _GPS_IFD = 0x8769, 0x8825
_MAKE, _MODEL, _SOFTWARE, _DATETIME = 0x010F, 0x0110, 0x0131, 0x0132
_ORIGINAL, _DIGITIZED, _OFFSET_ORIGINAL, _OFFSET_DIGITIZED = 0x9003, 0x9004, 0x9011, 0x9012
_USER_COMMENT, _EXPOSURE, _FNUMBER, _ISO, _FOCAL = 0x9286, 0x829A, 0x829D, 0x8827, 0x920A
_CAMERA_FIELDS = {_EXPOSURE: "exposure time", _FNUMBER: "aperture", _ISO: "ISO", _FOCAL: "focal length"}
_OFFSET = re.compile(r"[+-]\d{2}:\d{2}\Z")
_SCREENSHOT_NAME = re.compile(r"screen ?shot|bildschirmfoto|captura de pantalla|capture d.écran", re.IGNORECASE)
# File names messaging apps give photos they deliver or save: WhatsApp IMG-20261201-WA0001, Telegram
# photo_2026-12-01_10-00-00, Signal signal-2026-12-01-100000.
_RECEIVED_NAME = re.compile(r"^(?:IMG-\d{8}-WA\d+|photo_\d{4}-\d{2}-\d{2}_|signal-\d{4}-\d{2}-\d{2}-|"
                            r"received_\d+|FB_IMG_\d+)", re.IGNORECASE)


def _text(value, limit=120):
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str):
        return None
    value = value.replace("\x00", "").strip()
    if not value or any(ord(c) < 32 for c in value):
        return None
    return value[:limit]


def _taken(exif_ifd, ifd0):
    """When the photo was taken, as ISO 8601: with its UTC offset when the file gives one."""
    for key, offset_key in ((_ORIGINAL, _OFFSET_ORIGINAL), (_DIGITIZED, _OFFSET_DIGITIZED)):
        value = _text(exif_ifd.get(key), 40)
        if value:
            break
    else:
        value, offset_key = _text(ifd0.get(_DATETIME), 40), None
    if not value:
        return None
    try:
        stamp = datetime.strptime(value[:19], "%Y:%m:%d %H:%M:%S").isoformat()
    except ValueError:
        return None
    offset = _text(exif_ifd.get(offset_key), 10) if offset_key else None
    if offset and _OFFSET.fullmatch(offset):
        return {"taken": stamp + offset, "utc_offset": offset}
    return {"taken": stamp, "utc_offset": "not recorded"}


def _number(value):
    """A finite float, or ValueError: a rational with a zero denominator reads as NaN or infinity, which no
    store can keep."""
    number = float(value)
    if not isfinite(number):
        raise ValueError("not a finite number")
    return number


def _finite(value):
    """The same value without any number a store can't keep, at any depth."""
    if isinstance(value, dict):
        return {k: v for k, v in ((k, _finite(v)) for k, v in value.items()) if v is not None}
    if isinstance(value, list):
        return [v for v in map(_finite, value) if v is not None]
    if isinstance(value, float) and not isfinite(value):
        return None
    return value


def _degrees(value, ref):
    parts = [_number(part) for part in value]
    if len(parts) != 3:
        raise ValueError("expected degrees, minutes and seconds")
    degrees = parts[0] + parts[1] / 60 + parts[2] / 3600
    if ref in ("S", "W"):
        degrees = -degrees
    return round(degrees, 6)


def _position(gps):
    try:
        latitude = _degrees(gps[2], _text(gps.get(1), 1))
        longitude = _degrees(gps[4], _text(gps.get(3), 1))
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    found = {"latitude": latitude, "longitude": longitude}
    try:
        if 0x1F in gps and _number(gps[0x1F]) >= 0:
            found["accuracy_m"] = round(_number(gps[0x1F]), 1)
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        pass
    try:
        if 6 in gps:
            altitude = _number(gps[6])
            found["altitude_m"] = round(-altitude if gps.get(5) in (1, b"\x01") else altitude, 1)
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        pass
    return found


def _boxes(raw, start, end):
    position = start
    while position + 8 <= end:
        size = int.from_bytes(raw[position:position + 4], "big")
        kind = raw[position + 4:position + 8]
        header = 8
        if size == 1:
            size, header = int.from_bytes(raw[position + 8:position + 16], "big"), 16
        elif size == 0:
            size = end - position
        if size < header or position + size > end:
            return
        yield kind, position + header, position + size
        position += size


def _heif_exif(raw):
    """The Exif item of a HEIF/HEIC file, found through its item info (iinf) and locations (iloc)."""
    meta = next(((s, e) for kind, s, e in _boxes(raw, 0, len(raw)) if kind == b"meta"), None)
    if meta is None:
        return None
    exif_id, locations = None, {}
    for kind, start, end in _boxes(raw, meta[0] + 4, meta[1]):
        if kind == b"iinf":
            version = raw[start]
            count_size = 2 if version == 0 else 4
            for entry, s, _e in _boxes(raw, start + 4 + count_size, end):
                if entry != b"infe" or raw[s] < 2:
                    continue
                id_size = 2 if raw[s] == 2 else 4
                item = int.from_bytes(raw[s + 4:s + 4 + id_size], "big")
                if raw[s + 6 + id_size:s + 10 + id_size] == b"Exif":
                    exif_id = item
        elif kind == b"iloc":
            version = raw[start]
            sizes = raw[start + 4], raw[start + 5]
            offset_size, length_size = sizes[0] >> 4, sizes[0] & 15
            base_size, index_size = sizes[1] >> 4, (sizes[1] & 15 if version in (1, 2) else 0)
            at = start + 6
            id_size = 4 if version == 2 else 2
            count = int.from_bytes(raw[at:at + id_size], "big")
            at += id_size
            for _ in range(min(count, 4096)):
                item = int.from_bytes(raw[at:at + id_size], "big")
                at += id_size
                method = 0
                if version in (1, 2):
                    method = int.from_bytes(raw[at:at + 2], "big") & 15
                    at += 2
                at += 2  # data reference index
                base = int.from_bytes(raw[at:at + base_size], "big")
                at += base_size
                extents = int.from_bytes(raw[at:at + 2], "big")
                at += 2
                spans = []
                for _ in range(min(extents, 64)):
                    at += index_size
                    offset = int.from_bytes(raw[at:at + offset_size], "big")
                    at += offset_size
                    length = int.from_bytes(raw[at:at + length_size], "big")
                    at += length_size
                    spans.append((base + offset, length))
                if at > end:
                    return None
                if method == 0:
                    locations[item] = spans
    spans = locations.get(exif_id) if exif_id is not None else None
    if not spans or len(spans) != 1:
        return None
    offset, length = spans[0]
    if length > MAX_EXIF or offset + length > len(raw) or length < 4:
        return None
    block = raw[offset:offset + length]
    skip = int.from_bytes(block[:4], "big")
    return block[4 + skip:] if 4 + skip < len(block) else None


def _exif(raw, mime_type):
    if mime_type == "image/gif":  # the format has no Exif
        return None
    if mime_type in ("image/heic", "image/heif"):
        data = _heif_exif(raw)
        if not data:
            return None
        exif = Image.Exif()
        exif.load(data if data.startswith(b"Exif\x00\x00") else b"Exif\x00\x00" + data)
        return exif
    with Image.open(BytesIO(raw), formats=["PNG" if mime_type == "image/png" else "JPEG"]) as image:
        info = image.info.get("exif")
        if isinstance(info, bytes) and len(info) > MAX_EXIF:
            return None
        return image.getexif()


def _origin(found, filename, has_exif, markers, camera):
    evidence = []
    if markers:
        return {"value": "screenshot", "evidence": markers, "note": GUESS_NOTE}
    if camera:
        return {"value": "camera", "evidence": camera, "note": GUESS_NOTE}
    if filename and _RECEIVED_NAME.match(filename):
        evidence.append("file name follows a messaging app's pattern")
        return {"value": "received_or_saved", "evidence": evidence, "note": GUESS_NOTE}
    if not has_exif:
        evidence.append("no camera fields at all")
        return {"value": "received_or_saved" if found.get("format") in ("JPEG", "HEIF") else "unknown",
                "evidence": evidence, "note": GUESS_NOTE}
    evidence.append("metadata present but no camera fields")
    return {"value": "unknown", "evidence": evidence, "note": GUESS_NOTE}


def read(raw, mime_type, filename=None, width=None, height=None):
    """What an image or PDF says about itself. Never raises: anything unreadable is left out, and so is any
    number a store can't keep."""
    if mime_type == "application/pdf":
        return {}
    try:
        return _finite(_read(raw, mime_type, filename, width, height))
    except Exception:  # whatever a malformed file does, its metadata never fails the save
        return {"note": EVIDENCE_NOTE}


def _read(raw, mime_type, filename, width, height):
    found = {"format": "HEIF" if mime_type in ("image/heic", "image/heif") else
             "PNG" if mime_type == "image/png" else "GIF" if mime_type == "image/gif" else "JPEG"}
    if width and height:
        found["dimensions"] = {"width": width, "height": height}
    try:
        exif = _exif(raw, mime_type)
    except Exception:  # malformed metadata is left out, never an error
        exif = None
    ifd0, exif_ifd, gps = {}, {}, {}
    if exif:
        try:
            ifd0 = dict(exif)
            exif_ifd = dict(exif.get_ifd(_EXIF_IFD))
            gps = dict(exif.get_ifd(_GPS_IFD))
        except Exception:
            ifd0 = ifd0 or {}
    try:
        taken = _taken(exif_ifd, ifd0)
    except Exception:
        taken = None
    if taken:
        found.update(taken)
    try:
        position = _position(gps) if gps else None
    except Exception:
        position = None
    if position:
        found["position"] = position
    device = {k: v for k, v in (("make", _text(ifd0.get(_MAKE))), ("model", _text(ifd0.get(_MODEL)))) if v}
    if device:
        found["device"] = device
    software = _text(ifd0.get(_SOFTWARE))
    if software:
        found["software"] = software
    markers = []
    comment = _text(exif_ifd.get(_USER_COMMENT), 200) or ""
    if "screenshot" in comment.casefold():
        markers.append("screenshot marker in the file's metadata")
    if filename and _SCREENSHOT_NAME.search(filename):
        markers.append("file name says screenshot")
    camera = []
    if device:
        camera.append("camera make or model recorded")
    exposure = [name for key, name in _CAMERA_FIELDS.items() if key in exif_ifd]
    if exposure:
        camera.append("camera settings recorded (" + ", ".join(exposure) + ")")
    found["origin_hint"] = _origin(found, filename, bool(ifd0 or exif_ifd or gps), markers, camera)
    found.pop("format")
    found["note"] = EVIDENCE_NOTE
    return found


_POINT = re.compile(r"\s*(?:geo:)?\s*(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*\Z", re.IGNORECASE)


def point(text):
    """(latitude, longitude) from "LAT,LON" or a geo:LAT,LON key, or None."""
    match = _POINT.match(text) if isinstance(text, str) else None
    if not match:
        return None
    latitude, longitude = float(match.group(1)), float(match.group(2))
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return latitude, longitude


def distance_km(a, b):
    """Great-circle distance between two (latitude, longitude) points."""
    from math import asin, cos, radians, sin, sqrt
    lat1, lon1, lat2, lon2 = map(radians, (*a, *b))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0088 * asin(min(1.0, sqrt(h)))


def without_position(metadata):
    """The metadata for a search result: says a position exists, leaves the coordinates to an exact read."""
    if not isinstance(metadata, dict) or "position" not in metadata:
        return metadata
    return {**{k: v for k, v in metadata.items() if k != "position"},
            "position": {"present": True, "read": "an exact read of the input returns it"}}
