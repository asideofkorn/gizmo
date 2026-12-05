"""Bounded original-image validation and private storage outside Git objects."""

import base64
import binascii
from contextlib import contextmanager
import fcntl
import hashlib
from io import BytesIO
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from typing import Literal

from PIL import Image


ImageMime = Literal["image/png", "image/jpeg"]
MAX_BYTES = 512 * 1024
MAX_BASE64 = 4 * ((MAX_BYTES + 2) // 3)
MAX_PIXELS = 16_000_000
MAX_DIMENSION = 8192
_ID = re.compile(r"input-[0-9a-f]{64}\Z")
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_FORMATS = {"image/png": ("PNG", _PNG), "image/jpeg": ("JPEG", _JPEG)}


def _check_size(raw):
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError(f"Original image must contain 1–{MAX_BYTES} bytes.")
    return raw


def decode_inline(data):
    if not isinstance(data, str) or len(data) > MAX_BASE64:
        raise ValueError(f"Inline image must use base64 and at most {MAX_BASE64} ASCII characters.")
    if not data.isascii():
        raise ValueError("Supply standard base64 without line breaks or a data URI.")
    try:
        raw = base64.b64decode(data, validate=True)
    except binascii.Error:
        raise ValueError("Supply standard base64 without line breaks or a data URI.") from None
    return _check_size(raw)


def read_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        details = os.fstat(file.fileno())
        if not stat.S_ISREG(details.st_mode):
            raise ValueError("Expected a regular image file.")
        if details.st_size > MAX_BYTES:
            raise ValueError(f"Original image must contain 1–{MAX_BYTES} bytes.")
        return _check_size(file.read(MAX_BYTES + 1))


def _png_ends_at_iend(raw):
    # Pillow checks PNG chunk CRCs. Reject bytes after the first terminal chunk.
    offset = len(_PNG)
    while offset + 12 <= len(raw):
        length = int.from_bytes(raw[offset:offset + 4], "big")
        following = offset + 12 + length
        if raw[offset + 4:offset + 8] == b"IEND":
            return not length and following == len(raw)
        offset = following
    return False


def _jpeg_ends_at_eoi(raw):
    # Skip length-prefixed JPEG segments and scan entropy bytes for unstuffed
    # markers. An EOI inside an APP payload is data, not the end of the image.
    position, scanning, saw_scan = 2, False, False
    while position < len(raw):
        if scanning:
            position = raw.find(b"\xff", position)
            if position == -1:
                return False
        elif raw[position] != 0xff:
            return False
        while position < len(raw) and raw[position] == 0xff:
            position += 1
        if position == len(raw):
            return False
        marker = raw[position]
        position += 1
        if scanning and (marker == 0 or 0xd0 <= marker <= 0xd7):
            continue
        if marker == 0xd9:
            return saw_scan and position == len(raw)
        if marker == 0x01:
            continue
        if marker in (0, 0xd8) or 0xd0 <= marker <= 0xd7 or position + 2 > len(raw):
            return False
        length = int.from_bytes(raw[position:position + 2], "big")
        if length < 2 or position + length > len(raw):
            return False
        position += length
        scanning = marker == 0xda
        saw_scan = saw_scan or scanning
    return False


def inspect(raw, mime_type):
    _check_size(raw)
    declared = _FORMATS.get(mime_type)
    if declared is None or not raw.startswith(declared[1]):
        raise ValueError("Original image signature must match the declared PNG or JPEG MIME type.")
    image_format = declared[0]
    if ((image_format == "PNG" and not _png_ends_at_iend(raw))
            or (image_format == "JPEG" and not _jpeg_ends_at_eoi(raw))):
        raise ValueError("Original image is truncated or has excess container data.")
    try:
        with Image.open(BytesIO(raw), formats=[image_format]) as image:
            width, height = image.size
            if max(width, height) > MAX_DIMENSION or width * height > MAX_PIXELS:
                raise ValueError(f"Image dimensions exceed {MAX_DIMENSION} pixels per side or {MAX_PIXELS} total pixels.")
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("Original image capture accepts a single PNG or JPEG frame.")
            image.verify()
        with Image.open(BytesIO(raw), formats=[image_format]) as image:
            image.load()
    except (OSError, SyntaxError, Image.DecompressionBombError):
        raise ValueError("Original image could not be decoded as a complete PNG or JPEG.") from None
    return {"mime_type": mime_type, "sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw), "width": width, "height": height}


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class OriginalUnavailable(ValueError):
    """A published record exists without valid local original bytes."""


class Originals:
    """Local sidecar for one Git workspace and its shared publication ref."""

    def __init__(self, store):
        common = store._git("rev-parse", "--path-format=absolute", "--git-common-dir")
        self.root = Path(os.fsdecode(common.stdout.rstrip(b"\n"))) / "gizmo-originals-v1"

    def _path(self, source_id):
        if not _ID.fullmatch(source_id):
            raise ValueError("Expected an original image source ID.")
        return self.root / source_id

    @contextmanager
    def write_lock(self):
        self.root.mkdir(mode=0o700, exist_ok=True)
        _sync_directory(self.root.parent)
        if self.root.is_symlink() or self.root.stat().st_mode & 0o077:
            raise PermissionError("The workspace originals folder must be a private directory.")
        fd = os.open(self.root / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # An interrupted writer can leave temporary parts. No other writer
            # can own one while this lock is held.
            for partial in self.root.glob(".incoming-*"):
                partial.unlink()
            yield

    def put(self, source_id, raw, original):
        target = self._path(source_id)
        if target.exists() or target.is_symlink():
            self.read(source_id, original)
            _sync_directory(self.root)
            return
        with NamedTemporaryFile(dir=self.root, prefix=".incoming-", delete=False) as temporary:
            staged = Path(temporary.name)
            try:
                temporary.write(raw)
                temporary.flush()
                os.fsync(temporary.fileno())
                os.replace(staged, target)
                _sync_directory(self.root)
            finally:
                staged.unlink(missing_ok=True)

    def read(self, source_id, original):
        try:
            raw = read_file(self._path(source_id))
        except (OSError, ValueError):
            raise OriginalUnavailable("The stored image original is unavailable.") from None
        if len(raw) != original["size_bytes"] or hashlib.sha256(raw).hexdigest() != original["sha256"]:
            raise OriginalUnavailable("The stored image original does not match its receipt.")
        return raw

    def erase(self, source_id):
        self._path(source_id).unlink(missing_ok=True)
        _sync_directory(self.root)
