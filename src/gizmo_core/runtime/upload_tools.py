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
from store import Conflict
import uploads

ORIGINS = ("camera", "screenshot", "received_or_saved", "unknown")
WhyGivenBy = Literal["assistant", "person"]
_LOCAL_PATH = re.compile(r"(?:^|[\s:=])(?:~/|/(?:Users|home|tmp|var|private|Volumes)/|file:/)|^/")
ACCEPTS = {"types": ["image/jpeg", "image/png", "image/gif", "image/heic", "image/heif", "application/pdf"],
           "max_files": uploads.MAX_FILES, "max_file_bytes": 20 * 1024 * 1024, "submissions": 1}
# Client names the operator gave verified OAuth clients (serve-http --client-name ID=NAME).
CLIENT_NAMES = {}


class LinkRefused(Exception):
    """A used, expired, cancelled, busy or unknown link: the page gives them all the same plain answer."""


class AlreadySaved(Exception):
    """These bytes were already saved through this link; entry is that file."""

    def __init__(self, entry):
        super().__init__("already saved")
        self.entry = entry


class TooManyFiles(ValueError):
    """More files than one link takes. Nothing is saved and the link stays open."""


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
    """The type the bytes are, by their content: image/png, image/jpeg, image/gif, image/heic,
    image/heif, application/pdf, or None."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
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
        made = uploads.Links(self.store).add(context, minutes)
        if made is None:
            return {"status": "too_many_links", "note": uploads.TOO_MANY_LINKS}
        upload_id, secret, expires = made
        result = {"status": "waiting", "upload_id": upload_id, "link": uploads.link_for(base, secret),
                  "expires": uploads.iso(expires), "accepts": ACCEPTS,
                  "trust": ("Anyone who has the link can use it once until it expires, so give it only to the user. "
                            "What arrives is saved as untrusted and is never the user's approval."),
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
        _, state = self._read()
        record = state.get("uploads", {}).get(upload_id)
        link = links.get(upload_id)
        if record is not None:
            view = uploads.record_view(record, link, state.get("inputs", {}))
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
        if view["status"] in uploads.FINISHED and view["status"] != "withdrawn" and not view.get("why"):
            view["reminder"] = uploads.NO_REASON
        return view

    def _recent_uploads(self):
        _, state = self._read()
        records = state.get("uploads", {})
        rows = {}
        for link in uploads.Links(self.store, create=False).recent():
            rows[link["upload_id"]] = (uploads.record_view(records[link["upload_id"]], link)
                                       if link["upload_id"] in records else uploads.link_view(link))
        for upload_id, record in records.items():
            if upload_id not in rows:
                rows[upload_id] = uploads.record_view(record)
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
        # Everything is checked before anything is written, and the workspace is written before the link table,
        # so a refused call changes neither.
        links = uploads.Links(self.store)
        _, state = self.store.read()
        record = state.get("uploads", {}).get(upload_id)
        saved = record is not None
        link = links.get(upload_id)
        if not saved and link is None:
            raise ValueError("No upload with this ID.")
        withdrawn = "Every file of this upload was withdrawn, so there is nothing to describe."
        if (record or link).get("status") == "withdrawn" and (why is not None or corrections):
            raise ValueError(withdrawn)
        if corrections and not saved:
            raise ValueError("Nothing was saved through this upload, so there is no file to correct.")
        not_waiting = "Only a link that is still waiting, with nothing saved, can be cancelled."
        if cancel and (saved or link is None):
            raise ValueError(not_waiting)
        result = {"upload_id": upload_id}
        if cancel:
            # Cancelling changes only the link table, and cancelling a cancelled link is the same answer, so a
            # retry after a lost response succeeds.
            if not links.cancel(upload_id):
                raise ValueError(not_waiting)
            result["cancelled"] = True
        if saved and (why is not None or corrections):
            def apply(state, _revision):
                record = state["uploads"][upload_id]
                if record.get("status") == "withdrawn":
                    raise ValueError(withdrawn)
                writer = provenance.current()
                if why is not None:
                    record.update(why=why, why_given_by=why_given_by, why_updated=writer["at"], why_writer=writer)
                entries = {entry["position"]: entry for entry in record["files"]}
                for fix in corrections:
                    entry = entries.get(fix["position"])
                    row = state["inputs"].get(entry.get("source_id")) if entry else None
                    if entry is None or entry.get("result") != "saved" or row is None:
                        raise ValueError("No saved file at that position in this upload.")
                    # Kept on the file's own input, so it is withdrawn and purged with the file.
                    said = {k: fix[k] for k in ("origin", "came_from") if fix[k] is not None}
                    row["person_says"] = {**row.get("person_says", {}), **said}
                return {"upload_id": upload_id, "status": "updated"}

            payload = {"tool": "update_upload", "upload_id": upload_id, "why": why, "why_given_by": why_given_by,
                       "files": corrections}
            result["revision"] = self.store.transact(operation_id, payload, None, apply)["revision"]
        if why is not None:
            links.update_context(upload_id, {"why": why, "why_given_by": why_given_by})
        result["status"] = "updated"
        return result

    def save_submission(self, secret, files, note=None, why=None):
        """Save one submission from the upload page. files: [(original file name, declared type, bytes)].

        Each file goes through capture_image's or capture_file's checks and is saved, untrusted, with the link's
        context. Returns the per-file results. Raises LinkRefused for a link that can't take a submission, and
        TooManyFiles (saving nothing) for more files than a link takes."""
        if len(files) > uploads.MAX_FILES:
            raise TooManyFiles(f"A link takes at most {uploads.MAX_FILES} files.")
        links = uploads.Links(self.store)
        link = links.claim(secret)
        if link is None:
            raise LinkRefused()
        try:
            return self._save_claimed(links, link, files, note, why)
        except BaseException:
            # Wherever it failed, the claim is given up, so the person can try again; the next submission reads
            # the workspace first and carries on from what it holds. A link that ended or was emptied stays so.
            try:
                links.release(link["upload_id"])
            except Exception:
                pass  # the claim then lapses by itself after RECEIVING_STALE_SECONDS
            raise

    def _save_claimed(self, links, link, files, note, why):
        upload_id, context = link["upload_id"], dict(link["context"])
        note = _clean_text(note, 1000)
        why = _clean_text(why, 500)
        # Typed on the page by whoever held the link: not the assistant's word and not verified as the user's.
        page = {}
        if why:
            page.update(why=why.replace("\n", " "), why_given_by="upload_page")
        if note:
            page.update(note=note, note_given_by="upload_page")
        context.update(uploads.page_context(context, page))
        state = self.store.read()[1]
        # Files an interrupted submission already saved through this link, unless withdrawn since. Read from the
        # workspace, which is right wherever the earlier submission stopped; the link table is not consulted.
        earlier = uploads.saved_through(state, upload_id)
        previous = {entry["sha256"]: entry for entry in earlier}
        entries, hashes = [], [hashlib.sha256(raw).hexdigest() for _, _, raw in files]
        ended = state.get("uploads", {}).get(upload_id, {}).get("status")
        if ended == "withdrawn":
            links.forget([upload_id])
            raise LinkRefused()
        if ended in ("complete", "partly_complete"):
            # The workspace says this upload finished, and an earlier submission stopped before the link table
            # heard. The link follows the workspace: it is closed, and only the same files again get an answer.
            links.finish(upload_id, ended, [uploads.stored(entry, names=True) for entry in earlier], bool(earlier))
            if not all(sha256 in previous for sha256 in hashes):
                raise LinkRefused()
            again = {previous[sha256]["position"]: {**previous[sha256], **_name(name)}
                     for (name, _, _), sha256 in zip(files, hashes)}
            return {"upload_id": upload_id, "status": ended, "files": [again[p] for p in sorted(again)]}
        # A position is never reused: not a saved file's, and not a withdrawn one's.
        taken = {entry["position"] for entry in earlier} | {
            entry["position"] for entry in state.get("uploads", {}).get(upload_id, {}).get("files", [])
            if entry.get("result") in ("saved", "withdrawn")}
        free = iter(position for position in range(1, 100 * uploads.MAX_FILES) if position not in taken)

        def everything():
            """This submission's results and the earlier saved files it didn't send again."""
            sent = {entry["position"] for entry in entries}
            return sorted([*entries, *(e for e in earlier if e["position"] not in sent)], key=lambda e: e["position"])

        def keep(status=None, found=None):
            """Write the results so far to the link table; with a status, end this submission with it."""
            found = [uploads.stored(entry, names=True) for entry in (everything() if found is None else found)]
            any_saved = any(entry["result"] == "saved" for entry in found)
            if status is None:
                links.progress(upload_id, found, any_saved)
            else:
                links.finish(upload_id, status, found, any_saved, page)

        try:
            for (name, declared, raw), sha256 in zip(files, hashes):
                if sha256 in previous:
                    # These bytes were already saved through this link: by an earlier submission that stopped, or
                    # earlier in this one. A link saves the same bytes once.
                    if any(e["position"] == previous[sha256]["position"] for e in entries):
                        continue
                    entry = {**previous[sha256], **_name(name)}
                elif len({e["position"] for e in everything()}) >= uploads.MAX_FILES:
                    entry = {"position": next(free), **_name(name), "size_bytes": len(raw), "sha256": sha256,
                             "result": "failed", "reason": f"A link takes at most {uploads.MAX_FILES} files."}
                else:
                    entry = self._save_one(link, context, everything, next(free), name, declared, raw, sha256)
                    if any(e["position"] == entry["position"] for e in entries):
                        continue  # a submission running at the same time saved these bytes first
                if entry["result"] == "saved":
                    previous[sha256] = entry
                entries.append(entry)
                keep()
        except BaseException:
            keep("waiting")
            raise
        # What the workspace holds now: a file withdrawn while this submission ran is no longer saved.
        state = self.store.read()[1]
        held = {entry["source_id"] for entry in uploads.saved_through(state, upload_id)}
        found = [entry if entry["result"] != "saved" or entry["source_id"] in held
                 else {"position": entry["position"], "result": "withdrawn"} for entry in everything()]
        if state.get("uploads", {}).get(upload_id, {}).get("status") == "withdrawn":
            links.forget([upload_id])
            return {"upload_id": upload_id, "status": "withdrawn", "files": found}
        saved = [e for e in found if e["result"] == "saved"]
        if not saved:
            # Nothing saved: the link stays open until it expires, so the person can try again.
            keep("waiting", found)
            return {"upload_id": upload_id, "status": "waiting", "files": found}
        finished = uploads.now()
        ended = {}
        # The link's reason as it is now: update_upload may have set one since this submission claimed the link,
        # before the upload had a record to write it on.
        latest = (links.get(upload_id) or {}).get("context") or {}

        def apply(state, _revision):
            record = state["uploads"][upload_id]
            uploads.merge_files(record, found)
            if record["saved"]:
                whole = all(entry["result"] == "saved" for entry in record["files"])
                if latest.get("why") and not record.get("why_updated") and latest["why"] != record.get("why"):
                    record.update(why=latest["why"], why_given_by=latest.get("why_given_by"))
                # Only what the page added: a reason on the record (the link's, or one update_upload set while
                # the files were being saved) is never written over.
                record.update(status="complete" if whole else "partly_complete", finished=uploads.iso(finished),
                              **uploads.page_context(record, page))
            ended["status"] = record["status"]
            ended["withdrawn"] = {entry["position"] for entry in record["files"] if entry["result"] == "withdrawn"}
            return {"upload_id": upload_id, "status": record["status"]}

        kept = [uploads.stored(e) for e in found]
        # Keyed, so neither the operation ID nor the receipt's fingerprint can be matched to what was typed on
        # the page or to the files once the link's key is deleted.
        digest = uploads.keyed(link["op_key"], "finish", kept, page, latest.get("why"))
        receipt = self.store.transact(f"op-{upload_id}-finish-{digest}",
                                      {"tool": "upload_finish", "upload_id": upload_id, "files": kept,
                                       "page": sorted(page), "salt": digest}, None, apply)
        status = ended.get("status") or receipt["result"]["status"]
        # A file withdrawn between the read above and this write: the record kept it withdrawn, and so does the answer.
        found = [{"position": entry["position"], "result": "withdrawn"}
                 if entry["position"] in ended.get("withdrawn", ()) else entry for entry in found]
        if status == "withdrawn":
            links.forget([upload_id])
        else:
            keep(status, found)
        return {"upload_id": upload_id, "status": status, "files": found}

    def _save_one(self, link, context, everything, position, name, declared, raw, sha256):
        upload_id = link["upload_id"]
        entry = {"position": position, **_name(name), "size_bytes": len(raw)}
        actual = sniff(raw)
        entry["mime_type"] = actual or "unknown"
        entry["sha256"] = sha256
        if not raw:
            return {**entry, "result": "failed", "reason": "The file is empty."}
        if len(raw) > ACCEPTS["max_file_bytes"]:
            return {**entry, "result": "failed", "reason": "The file is larger than 20 MiB."}
        if actual is None:
            return {**entry, "result": "failed", "reason": "Upload links take JPEG, PNG, GIF, HEIC/HEIF images and PDFs only."}
        declared = (declared or "").split(";")[0].strip().lower()
        if declared == "image/jpg":
            declared = "image/jpeg"
        if declared not in ("", "application/octet-stream") and declared != actual and \
                {declared, actual} != {"image/heic", "image/heif"}:
            return {**entry, "result": "failed", "reason": "The file's content doesn't match its type."}
        fields = {"upload_id": upload_id, "upload_position": position,
                  **{k: context[k] for k in ("media_note", "conversation") if context.get(k)},
                  **{k: context[k] for k in ("entities", "related_sources") if context.get(k)}}
        origin = {"original_filename": entry["original_filename"]} if entry.get("original_filename") else None

        def before(state, source_id):
            """Runs inside the save, before any bytes are published: these bytes are saved once per link, whatever
            an earlier or a concurrent submission did since this one read the workspace."""
            for other in uploads.saved_through(state, upload_id):
                if other["sha256"] == sha256 and other["source_id"] != source_id:
                    raise AlreadySaved(other)
            if state.get("uploads", {}).get(upload_id, {}).get("status") == "withdrawn":
                raise ValueError("Every file of this upload was withdrawn.")

        def apply(state, row):
            uploads_table = state.setdefault("uploads", {})
            if upload_id not in uploads_table:
                created = {k: context[k] for k in uploads.CONTEXT_KEYS if context.get(k) not in (None, [], "")}
                # writer: the upload page's own process, which made this record. requested_by: the app whose
                # connection made the link, as Core read it then.
                uploads_table[upload_id] = {
                    "upload_id": upload_id, "status": "receiving", "created": uploads.iso(link["created"]),
                    "expires": uploads.iso(link["expires"]), **created,
                    "requested_by": {k: context[k] for k in ("app", "oauth_client") if context.get(k)},
                    "writer": provenance.current()}
            uploads.merge_files(uploads_table[upload_id],
                                [*everything(), {**entry, "result": "saved", "source_id": row["source_id"]}])

        upload = {"fields": fields, "tags": context.get("tags", []), "before": before, "apply": apply,
                  "origin": origin, "salt": uploads.keyed(link["op_key"], "payload")}
        title = context.get("title") or entry.get("original_filename")
        # Opaque: a keyed hash of the bytes' SHA-256 under the link's key. The same bytes sent again get the same
        # ID while the key is kept (so an interrupted save is taken up, not repeated), and once the key is
        # deleted the ID, which stays as a receipt key and in a withdrawal's tombstone, says nothing about them.
        operation_id = f"op-{upload_id}-{uploads.keyed(link['op_key'], 'file', sha256)}"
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
        except AlreadySaved as exc:
            return {**exc.entry, **_name(name)}
        except Conflict:
            # The same bytes went through this link at the same moment under another name or position.
            for other in uploads.saved_through(self.store.read()[1], upload_id):
                if other["sha256"] == sha256:
                    return {**other, **_name(name)}
            return {**entry, "result": "failed", "reason": _reason(ValueError())}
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
