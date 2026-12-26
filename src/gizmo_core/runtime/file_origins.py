"""Where a saved file came from: its own name and folder, matched by SHA-256 (operator backfill).

Saves made before Gizmo kept a file's own name (original_filename) and folder (source_folder) can get
them back when the same bytes are still on disk. The operator scans chosen folders; each saved input
whose fingerprint matches exactly one name-and-folder gets those two facts, with a record of the
backfill. Matches in several places are reported, never guessed. Nothing reads or keeps the path.
"""
import hashlib
from pathlib import Path
import tempfile

import file_import
import video_capture

MEDIA_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".heic", ".heif", *video_capture.EXTENSIONS}
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def fingerprint(row):
    """SHA-256 of what a saved input holds: an image's, document's or video's original bytes, otherwise its text."""
    if row.get("capture_kind") == "original_media":
        return (row.get("original_image") or row.get("original_file") or {}).get("sha256")
    return row.get("content_sha256")


def roots():
    """Folders too broad to describe a file: the home folder and the temporary folders."""
    found = {Path.home(), Path("/private/tmp"), Path("/tmp"), Path(tempfile.gettempdir())}
    return {root.resolve() for root in found if root.exists()}


def origin(path, broad=None):
    """The file's own name and the one folder it sits in, unless that folder is a root such as home."""
    broad = roots() if broad is None else broad
    found = {"original_filename": path.name}
    parent = path.parent
    if parent.name and not parent.name.startswith(".") and parent.resolve() not in broad:
        found["source_folder"] = parent.name
    return found


def scan(folders, max_bytes=file_import.MAX_FILE_BYTES):
    """{sha256: [paths]} for the text exports, images and videos under these folders, skipping hidden ones."""
    wanted = file_import.EXTENSIONS | MEDIA_EXTENSIONS
    index = {}
    for folder in folders:
        folder = Path(folder).expanduser().resolve()
        if not folder.is_dir():
            raise ValueError(f"Not a folder: {folder}")
        for path in sorted(folder.rglob("*")):
            relative = path.relative_to(folder).parts
            if any(part.startswith(".") for part in relative) or path.is_symlink() or not path.is_file():
                continue
            if path.suffix.casefold() not in wanted or path.stat().st_size > max_bytes:
                continue
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(block)
            index.setdefault(digest.hexdigest(), []).append(path)
    return index


def plan(state, index, broad=None):
    """What a backfill would record. Only inputs without original_filename are considered."""
    matched, ambiguous, unmatched = [], [], 0
    for source_id, row in sorted((state.get("inputs") or {}).items()):
        digest = fingerprint(row)
        if row.get("original_filename") or not digest or digest == EMPTY_SHA256:
            continue
        paths = index.get(digest)
        if not paths:
            unmatched += 1
            continue
        found = {tuple(sorted(origin(p, broad).items())) for p in paths}
        if len(found) == 1:
            matched.append({"source_id": source_id, "sha256": digest, "title": row.get("title"),
                            "filename": row.get("filename"), **dict(next(iter(found)))})
        else:
            ambiguous.append({"source_id": source_id, "title": row.get("title"),
                              "places": sorted(dict(f).get("source_folder", "") + "/" + dict(f)["original_filename"]
                                               for f in found)})
    return {"matched": matched, "ambiguous": ambiguous, "unmatched": unmatched}


def apply(state, operation_id, matches, today):
    """Record each match's original_filename and source_folder on its input, if still unset and unchanged."""
    rows = state.get("inputs") or {}
    applied, skipped = [], []
    for match in matches:
        row = rows.get(match["source_id"])
        if row is None or row.get("original_filename") or fingerprint(row) != match["sha256"]:
            skipped.append(match["source_id"])
            continue
        row["original_filename"] = match["original_filename"]
        if match.get("source_folder"):
            row["source_folder"] = match["source_folder"]
        row["origin_backfill"] = {"by": operation_id, "at": today, "matched_by": "sha256"}
        applied.append(match["source_id"])
    return {"applied": applied, "skipped": skipped}
