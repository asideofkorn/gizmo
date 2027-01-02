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

from store import Conflict


ImageMime = Literal["image/png", "image/jpeg", "image/gif", "image/heic", "image/heif"]
# Originals live in the private artifact folder, not in database rows, so a whole phone photo fits.
MAX_BYTES = 20 * 1024 * 1024
MAX_BASE64 = 4 * ((MAX_BYTES + 2) // 3)
MAX_PIXELS = 50_000_000  # 48 MP phone photos
MAX_DIMENSION = 10_000
# A small GIF can hold many frames that each expand to the whole canvas, so the work to decode it is capped too.
MAX_FRAMES = 1_000
MAX_ANIMATION_PIXELS = 500_000_000  # canvas pixels times frames
_TOO_LARGE = f"Image dimensions exceed {MAX_DIMENSION} pixels per side or {MAX_PIXELS} total pixels."
_ID = re.compile(r"input-[0-9a-f]{64}\Z")
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_GIF = (b"GIF87a", b"GIF89a")
_FORMATS = {"image/png": ("PNG", _PNG), "image/jpeg": ("JPEG", _JPEG), "image/gif": ("GIF", _GIF)}
_HEIF_MIMES = {"image/heic", "image/heif"}
# ftyp brands of still HEIF/HEIC images (ISO/IEC 23008-12); sequences and video brands are refused.
_HEIC_BRANDS = {b"heic", b"heix", b"heim", b"heis"}
_HEIF_BRANDS = _HEIC_BRANDS | {b"mif1", b"mif2"}
_HEIF_CONTAINERS = {b"meta", b"iprp", b"ipco"}


def _boxes(raw, start, end):
    """Yield (type, payload_start, box_end) for ISOBMFF boxes that exactly tile raw[start:end]."""
    position = start
    while position < end:
        if position + 8 > end:
            raise ValueError("truncated box header")
        size = int.from_bytes(raw[position:position + 4], "big")
        kind = raw[position + 4:position + 8]
        header = 8
        if size == 1:
            if position + 16 > end:
                raise ValueError("truncated box header")
            size, header = int.from_bytes(raw[position + 8:position + 16], "big"), 16
        elif size == 0:
            size = end - position
        if size < header or position + size > end:
            raise ValueError("box overruns its container")
        yield kind, position + header, position + size
        position += size


def _heif_size(raw, mime_type="image/heif"):
    """Validate the HEIF container structure and return the largest image's (width, height).

    Pillow cannot decode HEIF without a native plugin, so this checks the box structure only: an
    image ftyp brand first, boxes that tile the file exactly (no trailing data), image metadata and
    media data present, and the declared image spatial extents ('ispe')."""
    try:
        boxes = list(_boxes(raw, 0, len(raw)))
        if not boxes or boxes[0][0] != b"ftyp":
            raise ValueError("missing ftyp")
        _, start, end = boxes[0]
        major = raw[start:start + 4]
        brands = {major} | {raw[i:i + 4] for i in range(start + 8, end - 3, 4)}
        # The major brand decides the format (AVIF files also list mif1); HEIC also needs a HEVC brand.
        if major not in _HEIF_BRANDS or (mime_type == "image/heic" and not brands & _HEIC_BRANDS):
            raise ValueError("not a still HEIF image of the declared type")
        kinds = {kind for kind, _, _ in boxes}
        if b"meta" not in kinds or not kinds & {b"mdat", b"idat"}:
            raise ValueError("missing image metadata or data")
        extents = []

        def walk(kind, start, end):
            if kind == b"meta":
                start += 4  # FullBox version and flags
            for child, child_start, child_end in _boxes(raw, start, end):
                if child == b"ispe":
                    if child_end - child_start < 12:
                        raise ValueError("short ispe")
                    width = int.from_bytes(raw[child_start + 4:child_start + 8], "big")
                    height = int.from_bytes(raw[child_start + 8:child_start + 12], "big")
                    extents.append((width, height))
                elif child in _HEIF_CONTAINERS:
                    walk(child, child_start, child_end)

        for kind, start, end in boxes:
            if kind == b"meta":
                walk(kind, start, end)
        if not extents:
            raise ValueError("no image extents")
        width, height = max(extents, key=lambda size: size[0] * size[1])
        if not width or not height:
            raise ValueError("empty image extents")
        return width, height
    except ValueError as exc:
        raise ValueError(f"Original image is not a complete HEIF/HEIC file ({exc}).") from None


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


def _gif_frames(raw):
    """Walk a GIF's blocks without decoding them and return (width, height, frames).

    The blocks must run from the header to one trailer that is the file's last byte, and every frame must
    lie inside the canvas. This bounds the decoding work before Pillow sees the file."""
    def need(end):
        if end > len(raw):
            raise ValueError("Original image is truncated or has excess container data.")
        return end

    def colors(flags):
        return 3 << ((flags & 7) + 1) if flags & 0x80 else 0

    def sub_blocks(position):
        while True:
            need(position + 1)
            length = raw[position]
            position = need(position + 1 + length)
            if not length:
                return position

    need(13)
    width, height = (int.from_bytes(raw[i:i + 2], "little") for i in (6, 8))
    if not width or not height:
        raise ValueError("Original image could not be decoded as a complete GIF.")
    if max(width, height) > MAX_DIMENSION or width * height > MAX_PIXELS:
        raise ValueError(_TOO_LARGE)
    position, frames = need(13 + colors(raw[10])), 0
    while True:
        need(position + 1)
        kind = raw[position]
        if kind == 0x3b:  # trailer
            if position + 1 != len(raw):
                raise ValueError("Original image is truncated or has excess container data.")
            break
        if kind == 0x21:  # extension: label, then sub-blocks
            position = sub_blocks(position + 2)
        elif kind == 0x2c:  # one frame: descriptor, optional color table, LZW code size, sub-blocks
            need(position + 10)
            left, top, wide, high = (int.from_bytes(raw[position + i:position + i + 2], "little")
                                     for i in (1, 3, 5, 7))
            if not wide or not high or left + wide > width or top + high > height:
                raise ValueError("Original image could not be decoded: a GIF frame lies outside its canvas.")
            frames += 1
            if frames > MAX_FRAMES or frames * width * height > MAX_ANIMATION_PIXELS:
                raise ValueError(f"Animated image exceeds {MAX_FRAMES} frames or {MAX_ANIMATION_PIXELS} total "
                                 "pixels across its frames.")
            position = sub_blocks(position + 10 + colors(raw[position + 9]) + 1)
        else:
            raise ValueError("Original image could not be decoded as a complete GIF.")
    if not frames:
        raise ValueError("Original image could not be decoded: the GIF has no frame.")
    return width, height, frames


def _inspect_gif(raw):
    width, height, frames = _gif_frames(raw)
    try:
        with Image.open(BytesIO(raw), formats=["GIF"]) as image:
            for number in range(frames):
                image.seek(number)
                image.load()
    except (OSError, SyntaxError, EOFError, ValueError, IndexError, Image.DecompressionBombError):
        raise ValueError("Original image could not be decoded as a complete GIF.") from None
    return width, height, frames


def inspect(raw, mime_type):
    _check_size(raw)
    if mime_type in _HEIF_MIMES:
        width, height = _heif_size(raw, mime_type)
        if max(width, height) > MAX_DIMENSION or width * height > MAX_PIXELS:
            raise ValueError(_TOO_LARGE)
        return {"mime_type": mime_type, "sha256": hashlib.sha256(raw).hexdigest(),
                "size_bytes": len(raw), "width": width, "height": height}
    declared = _FORMATS.get(mime_type)
    if declared is None or not raw.startswith(declared[1]):
        raise ValueError("Original image signature must match the declared PNG, JPEG or GIF MIME type.")
    image_format = declared[0]
    if image_format == "GIF":
        width, height, frames = _inspect_gif(raw)
        return {"mime_type": mime_type, "sha256": hashlib.sha256(raw).hexdigest(),
                "size_bytes": len(raw), "width": width, "height": height, "frames": frames}
    if ((image_format == "PNG" and not _png_ends_at_iend(raw))
            or (image_format == "JPEG" and not _jpeg_ends_at_eoi(raw))):
        raise ValueError("Original image is truncated or has excess container data.")
    try:
        with Image.open(BytesIO(raw), formats=[image_format]) as image:
            width, height = image.size
            if max(width, height) > MAX_DIMENSION or width * height > MAX_PIXELS:
                raise ValueError(_TOO_LARGE)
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
    """The original bytes of one workspace's images, PDFs and videos.

    They are files in a private folder. A PostgreSQL workspace can keep them in its database instead
    (postgres_originals): then this opens no file, and new bytes commit in the same transaction as their record."""

    def __init__(self, store):
        self.store = store
        self.postgres = bool(getattr(store, "is_postgres", False))
        self._in_database = False  # Fixed by write_lock for the writes made under it.
        if self.postgres:
            self.root = store.artifact_root
            return
        common = store._git("rev-parse", "--path-format=absolute", "--git-common-dir")
        self.root = Path(os.fsdecode(common.stdout.rstrip(b"\n"))) / "gizmo-originals-v1"

    def _path(self, source_id):
        if not _ID.fullmatch(source_id):
            raise ValueError("Expected an original image source ID.")
        return self.root / source_id

    @contextmanager
    def write_lock(self):
        """Hold this around a save that adds originals, and around its commit."""
        if self.postgres:
            import postgres_originals
            if postgres_originals.location(self.store) == "database":
                # The commit takes the workspace row lock and checks the location again, so no file lock is needed.
                self._in_database = True
                try:
                    yield
                finally:
                    self._in_database = False
                return
        with self.files_lock():
            # A move to the database holds the same lock while it changes the location.
            if self.postgres and postgres_originals.location(self.store) == "database":
                raise Conflict("This workspace's originals just moved into its database; retry with the same operation_id.")
            yield

    @contextmanager
    def files_lock(self):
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

    def put(self, source_id, raw, original, state):
        """Keep the bytes of the record that state is about to commit."""
        if self._in_database:
            self._path(source_id)
            state.original_bytes[source_id] = (raw, original)
            return
        self.put_file(source_id, raw, original)

    def put_file(self, source_id, raw, original):
        target = self._path(source_id)
        if target.exists() or target.is_symlink():
            self.read_file(source_id, original)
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
        self._path(source_id)
        if self.postgres:
            import postgres_originals
            with self.store._connect() as conn:
                if postgres_originals.location(self.store, conn) == "database":
                    return self.verified(postgres_originals.read(self.store, conn, source_id), original)
        return self.read_file(source_id, original)

    def read_file(self, source_id, original):
        try:
            raw = read_file(self._path(source_id))
        except (OSError, ValueError):
            raise OriginalUnavailable("The stored image original is unavailable.") from None
        return self.verified(raw, original)

    @staticmethod
    def verified(raw, original):
        if raw is None:
            raise OriginalUnavailable("The stored image original is unavailable.")
        if len(raw) != original["size_bytes"] or hashlib.sha256(raw).hexdigest() != original["sha256"]:
            raise OriginalUnavailable("The stored image original does not match its receipt.")
        return raw

    def erase(self, source_id):
        """Erase a withdrawn original wherever a copy is, and say whether every copy is gone.

        A move leaves the earlier copy in place until the operator removes it, so both places are erased. A
        connection that may not erase (a login without DELETE, or without the folder) leaves the bytes, which no
        read returns once the record is withdrawn, for gizmo-core-postgres clean-originals."""
        self._path(source_id)
        erased = True
        in_database = False
        if self.postgres:
            import postgres_originals
            in_database = postgres_originals.location(self.store) == "database"
            erased = postgres_originals.erase(self.store, source_id)
        try:
            if in_database and not self.root.exists():
                return erased
            with self.files_lock():
                self.erase_file(source_id)
        except PermissionError:
            if not in_database:
                raise
            return False
        return erased

    def erase_file(self, source_id):
        self._path(source_id).unlink(missing_ok=True)
        _sync_directory(self.root)
