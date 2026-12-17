"""Core's upload tools: create a one-time link, read an upload, add its reason, and save a submission.

The link's bytes reach Core only through serve-uploads, which calls save_submission; the assistant learns
what was saved with get_upload. See uploads.py for the link's lifecycle.
"""
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Annotated, Any, Literal

from pydantic import Field

import provenance
import uploads

ORIGINS = ("camera", "screenshot", "received_or_saved", "unknown")
WhyGivenBy = Literal["assistant", "person"]
_LOCAL_PATH = re.compile(r"(?:^|[\s:=])(?:~/|/(?:Users|home|tmp|var|private|Volumes)/|file:/)|^/")
ACCEPTS = {"types": ["image/jpeg", "image/png", "image/heic", "image/heif", "application/pdf"],
           "max_files": uploads.MAX_FILES, "max_file_bytes": 20 * 1024 * 1024, "submissions": 1}
# Client names the operator gave verified OAuth clients (serve-http --client-name ID=NAME).
CLIENT_NAMES = {}


class LinkRefused(Exception):
    """A used, expired, cancelled, busy or unknown link: the page gives them all the same plain answer."""


def _line(value, name, limit):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError(f"Give {name} as one line of at most {limit} characters.")
    return value.strip()


def _ids(values, name):
    values = list(values or [])
    if len(values) > 50 or not all(isinstance(v, str) and v.strip() for v in values):
        raise ValueError(f"Give {name} as a list of at most 50 IDs.")
    return list(dict.fromkeys(v.strip() for v in values))


def sniff(raw):
    """The type the bytes are, by their content: image/png, image/jpeg, image/heic, image/heif,
    application/pdf, or None."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"%PDF-"):
        return "application/pdf"
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        brand = raw[8:12]
        if brand in (b"heic", b"heix", b"heim", b"heis"):
            return "image/heic"
        if brand in (b"mif1", b"mif2"):
            return "image/heif"
    return None


def _app():
    """Which app asked for the link: the operator's name for a verified OAuth client, else the local label."""
    client = provenance.CLIENT.get()
    if isinstance(client, str):
        client = {"saved_by": client}
    client = client or {}
    oauth = client.get("oauth_client")
    if oauth:
        return {"app": CLIENT_NAMES.get(oauth, oauth), "oauth_client": oauth}
    return {"app": client.get("app") or client.get("saved_by") or "unknown"}


def _client_key():
    client = provenance.CLIENT.get()
    if isinstance(client, dict):
        return client.get("oauth_client") or client.get("saved_by") or "local"
    return client or "local"


class UploadTools:
    def create_upload_link(self, title: str | None = None, why: str | None = None, media_note: str | None = None,
                           tags: list[str] | None = None, sensitivity: Literal["normal", "sensitive"] = "normal",
                           entities: list[str] | None = None, related_sources: list[str] | None = None,
                           conversation: str | None = None,
                           minutes: Annotated[int, Field(ge=1, le=uploads.MAX_LINK_MINUTES)] = uploads.LINK_MINUTES
                           ) -> dict[str, Any]:
        """Make a one-time link where the person uploads photos or PDFs from their phone or computer.

        Every argument is optional. why is the reason they are being saved, in one sentence from the
        conversation. conversation is a link or ID for this chat, only when you actually have one. The link
        expires after minutes (default 15), takes one submission of at most 10 files, and the upload ID it
        returns finds the upload later with get_upload."""
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        context = {"title": _line(title, "title", 300), "why": _line(why, "why", 500),
                   "media_note": _line(media_note, "media_note", 1000),
                   "conversation": _line(conversation, "conversation", 500)}
        tags = list(tags or [])
        if len(tags) > 20:
            raise ValueError("Give at most 20 tags.")
        for tag in tags:
            _line(tag, "each tag", 100)
            if _LOCAL_PATH.search(tag):
                raise ValueError("Tags must not contain a local path. Describe the source instead.")
        if sensitivity not in ("normal", "sensitive"):
            raise ValueError("Expected normal or sensitive.")
        entities, related = _ids(entities, "entities"), _ids(related_sources, "related_sources")
        if type(minutes) is not int or not 1 <= minutes <= uploads.MAX_LINK_MINUTES:
            raise ValueError(f"minutes is 1 to {uploads.MAX_LINK_MINUTES}.")
        base = uploads.public_url(self.store)
        if not base:
            return {"status": "not_set_up", "note": uploads.NOT_SET_UP}
        _, state = self.store.read()
        unknown = [e for e in entities if e not in state.get("entities", {})]
        unknown += [s for s in related if s not in state.get("inputs", {})]
        if unknown:
            raise ValueError("entities and related_sources must name entity handles and saved inputs in this "
                             "workspace; " + str(len(unknown)) + " didn't.")
        context.update(tags=tags, sensitivity=sensitivity, entities=entities, related_sources=related,
                       why_given_by="assistant" if context["why"] else None, **_app())
        upload_id, secret, expires = uploads.Links(self.store).add(context, minutes)
        result = {"status": "waiting", "upload_id": upload_id, "link": uploads.link_for(base, secret),
                  "expires": uploads.iso(expires), "accepts": ACCEPTS,
                  "next_step": ("Give the user the link now. Then call get_upload(upload_id, wait_seconds=120) "
                                "once. If it isn't finished, ask them to say when they are done and look it up by "
                                "this upload ID. Report what was saved and what failed.")}
        if not context["why"]:
            result["reminder"] = uploads.NO_REASON
        return result

    def get_upload(self, upload_id: str | None = None,
                   wait_seconds: Annotated[int, Field(ge=0, le=uploads.MAX_WAIT)] = 0) -> dict[str, Any]:
        """Read an upload by its ID: status, reason, context, app and each file's result. With no ID, list
        recent uploads. wait_seconds (at most 200) holds the answer until the upload finishes or the wait
        ends; a wait that ends first says the upload is still waiting, which is not an error."""
        if upload_id is None:
            return self._recent_uploads()
        upload_id = uploads.check_id(upload_id)
        if type(wait_seconds) is not int or not 0 <= wait_seconds <= uploads.MAX_WAIT:
            raise ValueError(f"wait_seconds is 0 to {uploads.MAX_WAIT}.")
        links = uploads.Links(self.store, create=False)
        waited = None
        if wait_seconds:
            # The wait reads only the link table, through short connections: no workspace transaction or lock.
            with uploads.wait_slot(_client_key()) as allowed:
                started = time.monotonic()
                link = links.get(upload_id)
                while allowed and link is not None and link["status"] not in uploads.FINISHED:
                    left = wait_seconds - (time.monotonic() - started)
                    if left <= 0:
                        break
                    time.sleep(min(uploads.POLL_SECONDS, left))
                    link = links.get(upload_id)
                waited = {"seconds": round(time.monotonic() - started, 1),
                          "ended": ("not_allowed" if not allowed else
                                    "finished" if link is None or link["status"] in uploads.FINISHED else "wait_ended")}
        _, state = self.store.read()
        record = state.get("uploads", {}).get(upload_id)
        link = links.get(upload_id)
        if record is not None:
            view = uploads.record_view(record, link)
        elif link is not None:
            view = uploads.link_view(link)
        else:
            raise ValueError("No upload with this ID. An unused link is deleted 7 days after it expired.")
        if waited:
            view["wait"] = waited
            if waited["ended"] == "not_allowed":
                view["wait_note"] = ("This app already has the most waiting calls allowed; this answer didn't wait. "
                                     "Ask the user to say when they are done, then look it up again.")
            elif view["status"] in ("waiting", "receiving"):
                view["wait_note"] = ("Still waiting: not an error. Ask the user to say when they are done, then look "
                                     "it up again by this upload ID.")
        if view["status"] in uploads.FINISHED and not view.get("why"):
            view["reminder"] = uploads.NO_REASON
        return view

    def _recent_uploads(self):
        _, state = self.store.read()
        records = state.get("uploads", {})
        rows = {}
        for link in uploads.Links(self.store, create=False).recent():
            rows[link["upload_id"]] = (uploads.record_view(records[link["upload_id"]], link)
                                       if link["upload_id"] in records else uploads.link_view(link))
        for upload_id, record in records.items():
            rows.setdefault(upload_id, uploads.record_view(record))
        listed = sorted(rows.values(), key=lambda row: row.get("created", ""), reverse=True)[:uploads.RECENT]
        brief = ("upload_id", "status", "title", "why", "created", "finished", "app", "saved")
        return {"uploads": [{**{k: row[k] for k in brief if row.get(k) is not None},
                             "files": len(row.get("files", []))} for row in listed],
                "next_step": "Read one with get_upload(upload_id)."}

    def update_upload(self, operation_id: str, upload_id: str, why: str | None = None,
                      why_given_by: WhyGivenBy = "person", cancel: bool = False,
                      files: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Add or correct an upload's reason, cancel a link that is still waiting, or record what the person
        says about a saved file: files=[{position, origin, came_from}], origin one of camera, screenshot,
        received_or_saved or unknown, came_from who sent or made it. why_given_by says whether the person said
        the reason or you inferred it from the conversation. What the person says is kept apart from what Core
        read from the file."""
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        upload_id = uploads.check_id(upload_id)
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("Expected a nonempty operation ID.")
        why = _line(why, "why", 500)
        if why_given_by not in ("assistant", "person"):
            raise ValueError("why_given_by is assistant or person.")
        corrections = []
        for item in files or []:
            if not isinstance(item, dict) or type(item.get("position")) is not int:
                raise ValueError("Each file correction needs its position in the upload.")
            origin = item.get("origin")
            if origin is not None and origin not in ORIGINS:
                raise ValueError("origin is one of " + ", ".join(ORIGINS) + ".")
            came_from = _line(item.get("came_from"), "came_from", 200)
            if origin is None and came_from is None:
                raise ValueError("Give origin or came_from for each file.")
            corrections.append({"position": item["position"], "origin": origin, "came_from": came_from})
        if why is None and not cancel and not corrections:
            raise ValueError("Give why, cancel=true or files to change.")
        links = uploads.Links(self.store, create=False)
        result = {"upload_id": upload_id}
        if cancel:
            if not links.cancel(upload_id):
                raise ValueError("Only a link that is still waiting can be cancelled.")
            result["cancelled"] = True
        _, state = self.store.read()
        saved = upload_id in state.get("uploads", {})
        if why is not None:
            found = links.update_context(upload_id, {"why": why, "why_given_by": why_given_by})
            if not found and not saved:
                raise ValueError("No upload with this ID.")
        if corrections and not saved:
            raise ValueError("Nothing was saved through this upload, so there is no file to correct.")
        if saved and (why is not None or corrections):
            stamp = provenance.stamp()["saved_at"]

            def apply(state, _revision):
                record = state["uploads"][upload_id]
                if why is not None:
                    record.update(why=why, why_given_by=why_given_by, why_updated=stamp)
                entries = {entry["position"]: entry for entry in record["files"]}
                for fix in corrections:
                    entry = entries.get(fix["position"])
                    if entry is None or entry.get("result") != "saved":
                        raise ValueError("No saved file at that position in this upload.")
                    said = {k: fix[k] for k in ("origin", "came_from") if fix[k] is not None}
                    entry["person_says"] = {**entry.get("person_says", {}), **said}
                    row = state["inputs"].get(entry["source_id"])
                    if row is not None:
                        row["person_says"] = {**row.get("person_says", {}), **said}
                return {"upload_id": upload_id, "status": "updated"}

            payload = {"tool": "update_upload", "upload_id": upload_id, "why": why, "why_given_by": why_given_by,
                       "files": corrections}
            result["revision"] = self.store.transact(operation_id, payload, None, apply)["revision"]
        result["status"] = "updated"
        return result

    def save_submission(self, secret, files, note=None, why=None):
        """Save one submission from the upload page. files: [(original file name, declared type, bytes)].

        Each file goes through capture_image's or capture_file's checks and is saved with the link's context.
        Returns the per-file results. Raises LinkRefused for a link that can't take a submission."""
        link = uploads.Links(self.store).claim(secret)
        if link is None:
            raise LinkRefused()
        upload_id, context = link["upload_id"], dict(link["context"])
        note = _clean_text(note, 1000)
        why = _clean_text(why, 500)
        if why and not context.get("why"):
            context.update(why=why, why_given_by="person")
        if note:
            context["note"] = note
        previous = {entry["sha256"]: entry for entry in (link["attempt"] or []) if entry.get("result") == "saved"}
        entries = []
        links = uploads.Links(self.store)
        try:
            for position, (name, declared, raw) in enumerate(files[:uploads.MAX_FILES], 1):
                entries.append(self._save_one(link, context, entries, position, name, declared, raw, previous))
                links.progress(upload_id, entries, any(e["result"] == "saved" for e in entries))
            for position in range(uploads.MAX_FILES + 1, len(files) + 1):
                name = files[position - 1][0]
                entries.append({"position": position, **_name(name), "result": "failed",
                                "reason": f"A link takes at most {uploads.MAX_FILES} files."})
        except BaseException:
            links.finish(upload_id, "waiting", entries, any(e["result"] == "saved" for e in entries), context)
            raise
        saved = [e for e in entries if e["result"] == "saved"]
        if not saved:
            # Nothing saved: the link stays open until it expires, so the person can try again.
            links.finish(upload_id, "waiting", entries, False, context)
            return {"upload_id": upload_id, "status": "waiting", "files": entries}
        status = "complete" if len(saved) == len(entries) else "partly_complete"
        finished = uploads.now()

        def apply(state, _revision):
            record = state["uploads"][upload_id]
            record.update(status=status, finished=uploads.iso(finished), files=entries, saved=len(saved),
                          **{k: context.get(k) for k in ("why", "why_given_by", "note")})
            return {"upload_id": upload_id, "status": status}

        digest = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()[:16]
        self.store.transact(f"op-{upload_id}-finish-{digest}", {"tool": "upload_finish", "upload_id": upload_id,
                                                                 "files": entries}, None, apply)
        links.finish(upload_id, status, entries, True, context)
        return {"upload_id": upload_id, "status": status, "files": entries}

    def _save_one(self, link, context, entries, position, name, declared, raw, previous):
        upload_id = link["upload_id"]
        entry = {"position": position, **_name(name), "size_bytes": len(raw)}
        actual = sniff(raw)
        entry["mime_type"] = actual or declared or "unknown"
        sha256 = hashlib.sha256(raw).hexdigest()
        entry["sha256"] = sha256
        if not raw:
            return {**entry, "result": "failed", "reason": "The file is empty."}
        if len(raw) > ACCEPTS["max_file_bytes"]:
            return {**entry, "result": "failed", "reason": "The file is larger than 20 MiB."}
        if actual is None:
            return {**entry, "result": "failed", "reason": "Gizmo keeps JPEG, PNG, HEIC/HEIF photos and PDFs only."}
        declared = (declared or "").split(";")[0].strip().lower()
        if declared == "image/jpg":
            declared = "image/jpeg"
        if declared not in ("", "application/octet-stream") and declared != actual and \
                {declared, actual} != {"image/heic", "image/heif"}:
            return {**entry, "result": "failed", "reason": "The file's content doesn't match its type."}
        if sha256 in previous:
            # A retried submission: these bytes were already saved through this link.
            return {**previous[sha256], "position": position}
        fields = {"upload_id": upload_id, "upload_position": position,
                  **{k: context[k] for k in ("media_note", "conversation") if context.get(k)},
                  **{k: context[k] for k in ("entities", "related_sources") if context.get(k)}}
        origin = {"original_filename": entry["original_filename"]} if entry.get("original_filename") else None

        def apply(state, row):
            uploads_table = state.setdefault("uploads", {})
            if upload_id not in uploads_table:
                created = {k: v for k, v in context.items() if v not in (None, [], "")}
                uploads_table[upload_id] = {"upload_id": upload_id, "status": "receiving",
                                            "created": uploads.iso(link["created"]),
                                            "expires": uploads.iso(link["expires"]), "why": None, **created}
            record = uploads_table[upload_id]
            record["files"] = [*entries, {**entry, "result": "saved", "source_id": row["source_id"]}]
            record["saved"] = sum(1 for e in record["files"] if e["result"] == "saved")

        upload = {"fields": fields, "tags": context.get("tags", []), "apply": apply, "origin": origin}
        title = context.get("title") or entry.get("original_filename")
        operation_id = f"op-{upload_id}-{position}-{sha256[:24]}"
        revision = self.store.read()[0]
        try:
            if actual == "application/pdf":
                receipt = self._capture_file(operation_id, revision, title=title,
                                             filename=entry.get("original_filename"), tags=["file", "pdf",
                                             *context.get("tags", [])], sensitivity=context.get("sensitivity", "normal"),
                                             raw=raw, upload=upload)
            else:
                receipt = self._capture_image(operation_id, revision, actual, title=title,
                                              filename=entry.get("original_filename"),
                                              sensitivity=context.get("sensitivity", "normal"), raw=raw, upload=upload)
        except ValueError as exc:
            return {**entry, "result": "failed", "reason": _reason(exc)}
        result = receipt["result"]
        entry.update(result="saved", source_id=result["source_id"])
        for key in ("same_content_as",):
            if result.get(key):
                entry[key] = result[key]
        read = result.get("file_metadata") or {}
        entry["date_and_location"] = {"taken": "taken" in read, "position": "position" in read}
        return entry


def _name(name):
    """The file's own name as the browser sent it: the last path part, one line, at most 255 characters."""
    if not isinstance(name, str):
        return {}
    name = Path(name.replace("\\", "/")).name.strip()
    if not name or len(name) > 255 or any(ord(c) < 32 for c in name):
        return {}
    return {"original_filename": name}


def _clean_text(value, limit):
    if not isinstance(value, str):
        return None
    value = value.replace("\r\n", "\n").strip()
    if not value:
        return None
    return "".join(c for c in value if c == "\n" or ord(c) >= 32)[:limit]


def _reason(exc):
    """A failure the page and get_upload may show: Core's check messages name no file, position or device."""
    text = str(exc)
    for known in ("dimensions", "truncated", "signature", "decoded", "HEIF", "PDF", "bytes", "frame"):
        if known in text:
            return text[:300]
    return "The file didn't pass Gizmo's checks."
