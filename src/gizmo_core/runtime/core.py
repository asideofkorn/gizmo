"""Local, workspace-scoped capability layer shared by CLI and MCP."""
import base64
import copy
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Annotated, Any, get_args, Literal
from urllib.parse import urlsplit

from pydantic import BeforeValidator, Field

from core_version import VERSION
import entity_domain
import document_capture
import file_import
import file_metadata
import file_origins
import image_capture
from image_capture import ImageMime
import input_capture
import provenance
import request_metrics
from input_capture import CaptureKind
import inventory_domain
from guidance import planning_query, task_guidance
import recipe_domain
import record_approval
import source_trust
import withdrawn_support
import search_terms
import task_domain
import uploads
import workspace_label
from store import REVISION_CHANGED, Store, Conflict
from upload_tools import UploadTools


InputType = Literal["external-article", "call-transcript", "observation", "feature-request",
                    "support-ticket", "research", "recipe", "file"]
InputCoverage = Literal["full", "excerpt", "summary", "user_description", "reference", "transcribed"]
Sensitivity = Literal["normal", "sensitive"]
# Names and order come from source_trust.LEVELS only.
TrustLevel = Literal[source_trust.LEVELS]
AuthorKind = Literal[source_trust.AUTHOR_KINDS]
Channel = Literal[source_trust.CHANNELS]

# Domains with Core-owned meaning. Records in any other domain stay usable but are
# labelled provisional until a reviewed domain contract exists (DR-017).
KNOWN_DOMAINS = {"general", "inputs", "inventory", "recipes", "tasks"}
SEARCH_LIMIT = 25
PASSAGES_PER_SOURCE = 3
# A whole-file capture can list thousands of source paths. Search matches carry the
# first few plus the total; an exact read of the input returns the complete list.
SOURCES_IN_SEARCH = 20
# Question words that carry no topic. Coverage is judged on the remaining terms.
GENERIC_TERMS = {"about", "agree", "agreed", "any", "anything", "decide", "decided", "decision", "discuss",
                 "discussed", "know", "mention", "mentioned", "my", "our", "plan", "planned", "remember",
                 "said", "say", "talk", "talked", "tell", "think", "thought", "was", "were", "with", "you", "recently", "saved", "give", "person", "persons", "role", "roles"}
_LOCAL_PATH = re.compile(r"(?:^|[\s:=])(?:~/|/(?:Users|home|tmp|var|private|Volumes)/|file:/)|^/")
_ID_SHAPED = re.compile(r"\S*[0-9a-f]{12,}\S*")


READS = ("discover", "get_context", "list_tasks", "find_tasks", "resolve_entity", "identity_questions",
         "get_capture_receipt", "find_input_captures", "get_image_original", "get_input_passage",
         "get_capture_skill", "get_upload")
WRITES = ("create_upload_link", "update_upload", "capture_entity", "correct_entity", "confirm_identity", "capture_file", "capture_task", "set_task_status", "update_task", "capture_input", "raise_input_trust", "withdraw_input", "capture_observation",
          "record_decision", "record_feedback", "correct_record", "withdraw_record", "propose_operation",
          "report_outcome", "propose_improvement", "capture_image")
CORRECTABLE = ("subject", "text", "sources", "status", "rationale", "alternatives", "proposed_by", "decided_by",
               "verification")
IDENTITY_NOTE = ("Some entities here may be the same as another handle (open_identity). If the answer depends on "
                 "it and the user is here, ask them, then record the answer with confirm_identity. Otherwise "
                 "answer from what is known and say which handle you used. Never treat them as one unless confirmed.")
READ_MORE = "If the user asks for more, read the full input with get_context(query=source_id, domain=\"inputs\") and share it."


def _required(value: str, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Expected a nonempty {field}.")


# Apps often send a decision's single alternative as plain text instead of a one-item list; keep it as
# that one alternative. A list sent as JSON text is still parsed into its items before this runs.
Alternatives = Annotated[list[str] | None, BeforeValidator(lambda value: [value] if isinstance(value, str) else value)]


_CAPTURE_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(Z|[+-]\d{2}:\d{2})?)?")


def _capture_date(value):
    """Accept the precision the source shows: a YYYY-MM-DD date, or an RFC 3339 timestamp with its offset.
    A time without an offset names no instant, so it is refused rather than guessed."""
    if value is None:
        return
    match = _CAPTURE_DATE.fullmatch(value) if isinstance(value, str) else None
    try:
        if match:
            date.fromisoformat(value[:10])
            if len(value) > 10:
                datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        match = None
    if match and len(value) > 10 and not match.group(1):
        raise ValueError("A capture time needs its timezone offset (2026-01-01T11:58:00-08:00 or "
                         "2026-01-01T19:58:00Z). Send the date alone if the offset is unknown.")
    if not match:
        raise ValueError("Use a YYYY-MM-DD capture date, or an RFC 3339 timestamp with offset when the source "
                         "shows the time, or null when unknown.")


def _capture_day(value):
    """The date part of a capture date or timestamp, for paths and readers that keep a date."""
    return value[:10] if value else None


def _domain(value):
    # Preserve custom domain identifiers exactly. Reserve both spellings for
    # the recipe adapter so an alias cannot bypass pinned-revision validation.
    if isinstance(value, str) and value.strip().casefold() in {"recipe", "recipes"}:
        return "recipes"
    return value


_terms = search_terms.terms


def _today():
    return datetime.now(timezone.utc).date().isoformat()


def _decision_rules(status, proposed_by, decided_by):
    if status not in ("proposed", "stated", "confirmed"):
        raise ValueError("Unknown decision status.")
    for value, field in ((proposed_by, "proposed_by"), (decided_by, "decided_by")):
        if value is not None:
            _required(value, field)
    if status == "proposed" and decided_by is not None:
        raise ValueError("A proposed decision has no decided_by. Record who accepted it with status=stated.")
    if status != "proposed" and decided_by is None:
        raise ValueError("Supply decided_by for a stated or confirmed decision, or record it as proposed.")


def _chain(events, record_id):
    """Every version of a corrected record, oldest first."""
    first = record_id
    while events.get(first, {}).get("supersedes") in events:
        first = events[first]["supersedes"]
    versions = [first]
    while events[versions[-1]].get("superseded_by") in events:
        versions.append(events[versions[-1]]["superseded_by"])
    return versions


def _passages(content, terms, limit=PASSAGES_PER_SOURCE):
    """Return the lines that contain query terms, with 1-based line numbers."""
    found = []
    for number, line in enumerate(content.splitlines(), 1):
        if terms & _terms(line):
            found.append({"line": number, "text": line.strip()[:240]})
            if len(found) == limit:
                break
    return found


def _put_input(state, operation_id, metadata, body, fields):
    path, source_id = fields["path"], fields["source_id"]
    if state.exists(path):
        raise ValueError("A committed input already occupies this path.")
    # The import date and save provenance are recorded at publication so retries keep their fingerprint.
    stored = {**metadata, "ingested": _today(), **provenance.stamp()}
    # JSON strings/arrays are valid YAML and quote user-provided delimiters.
    header = "\n".join(f"{key}: {json.dumps(value)}" for key, value in stored.items())
    state.write_bytes(path, f"---\n{header}\n---\n".encode() + body)
    row = {**fields, **{k: stored[k] for k in ("ingested", "saved_at", "saved_by", "app", "session", "core", "writer") if k in stored}}
    state.setdefault("inputs", {})[source_id] = {**row, "operation_id": operation_id}
    return row


def _request(fields, **given):
    """A capture's operation payload: what the caller sent. The level and provenance Core derives from it are left
    out and the arguments are added only when given, so a retry with the same arguments as before trust levels
    existed matches its receipt."""
    return {**{k: v for k, v in fields.items() if k not in ("trust", "provenance")},
            **{k: v for k, v in given.items() if v is not None}}


def _upload_salt(upload):
    """For a file from an upload link: a value only the link's key gives, mixed into the operation payload so
    the receipt's fingerprint can't be matched to the file once that key is deleted."""
    return {"upload_salt": upload["salt"]} if upload and upload.get("salt") else {}


def _refuse_taken(state, op):
    """An operation ID becomes its new record's ID, so it may not be one that something else already has. Runs only
    for a new operation: a retry is answered from its receipt first."""
    if any(op in (state.get(name) or {}) for name in ("inputs", "events", "personal_tasks", "entities", "proposals", "uploads",
                                                      "source_registry", "withdrawn_inputs", "withdrawn_records")) \
            or op in withdrawn_support.stubs(state):
        raise ValueError("This operation_id is already the ID of a saved record. Use a new, opaque operation ID.")


def _refuse_affected(state, record_id, done):
    """A write must neither return the content reads withhold nor carry it forward under the remaining sources, as
    if those were what it rested on (withdrawn_support)."""
    if withdrawn_support.record_status(state, record_id) != withdrawn_support.SUPPORTED:
        raise ValueError(f"{record_id} rests on withdrawn evidence and its content is withheld, so it cannot be {done}. "
                         "If what remains still supports it, save it again citing only the remaining sources.")


def _source_ref(value):
    """A stable ID for where a file came from, such as opencarry:33FA8C, drive:<file ID> or granola:<note ID>."""
    if value is None:
        return None
    _required(value, "source reference")
    value = value.strip()
    if len(value) > 200 or any(ord(c) < 32 for c in value) or _LOCAL_PATH.search(value):
        raise ValueError("Give source_ref as one short stable ID, such as opencarry:33FA8C or drive:<file ID>, "
                         "never a local path.")
    return value


def _brief(row):
    keys = ("source_id", "title", "filename", "original_filename", "source_folder", "source_ref", "captured",
            "saved_at", "capture_kind", "type")
    return {k: row[k] for k in keys if row.get(k) is not None}


def _same_as(state, source_id, fingerprint, source_ref):
    """Earlier saves of the same bytes, or from the same source. Reported, never refused."""
    rows = state.get("inputs", {})
    found = {}
    same = sorted(k for k, row in rows.items() if k != source_id and fingerprint and file_origins.fingerprint(row) == fingerprint)
    if same:
        found["same_content_as"] = same
    if source_ref:
        alike = sorted(k for k, row in rows.items() if k != source_id and row.get("source_ref") == source_ref)
        if alike:
            found["same_source_ref_as"] = alike
    if found:
        found["duplicate_note"] = ("Gizmo already holds these bytes or this source; this save was kept. If it was "
                                   "a repeat, tell the user and withdraw one with withdraw_input if they want.")
    return found


class Core(UploadTools):
    def __init__(self, root: Path, *, writable: bool = False, can_execute: bool = False,
                 file_roots: list[Path] | None = None, can_review: bool | None = None, unattended: bool = False,
                 label: str | None = None, default_workspace: bool = False):
        """file_roots: folders whose files capture_file may read by path. Only a local connection sets
        them; without them a file must be sent as content. label: the operator-set workspace label
        (workspace_label); with it, discover and every write answer name the workspace. default_workspace:
        the operator marks this as the device's default workspace (guidance only; discover says so)."""
        if can_execute and not writable:
            raise ValueError("Executing operations requires a writable profile.")
        from backend import open_store
        self.store = open_store(root, role="operator" if writable else "reader")
        self.writable = writable
        self.can_execute = can_execute
        # Scheduled and unattended runs cannot record the user's approval on any record (DR-027).
        self.unattended = bool(unattended)
        # Evolution review (domain approval, user corrections, repairs) is operator authority; an
        # apply profile executes confirmed proposals without it.
        self.can_review = can_execute if can_review is None else can_review
        if self.can_review and not can_execute:
            raise ValueError("Review tools require an execution-enabled profile.")
        self.file_roots = [Path(r).expanduser().resolve() for r in (file_roots or [])]
        self.root = Path(root)
        self.label = workspace_label.check_label(label)
        self.default_workspace = workspace_label.check_default(default_workspace)

    def _capabilities(self):
        import evolution
        return [*READS, *evolution.READ_TOOLS, *(WRITES if self.writable else ()),
                *(("execute_operation",) if self.can_execute else ())]

    def _evolution(self):
        # Separate publication ref: legacy writes do not alter versioned contracts or claims.
        from evolution import Evolution
        return Evolution(self.store.root, writable=self.writable, can_execute=self.can_review,
                         unattended=self.unattended)

    def _has_evolution(self):
        from evolution import EvolutionStore
        if getattr(self.store, "is_postgres", False):
            return True
        return self.store._resolve(EvolutionStore.ref, confirm=False) is not None

    def get_capture_skill(self, expected_sha256: str | None = None) -> dict[str, Any]:
        """Return Core's capture skill (SKILL.md text and SHA-256). Guidance only: it grants no permission.
        Pass expected_sha256 to confirm a copy you already hold is current."""
        import capture_skill
        return capture_skill.get_skill(expected_sha256)

    def discover(self, task: str | None = None, domain: str | None = None) -> dict[str, Any]:
        """List workspace capabilities and return optional task- and domain-specific guidance."""
        revision, state = self._read()
        evolution, approvals = (self._evolution().overview(domain) if self._has_evolution() else
                                ({"revision": self.store._initial_revision(), "domains": [], "provisional_domains": []}, None))
        event_domains = {_domain(row["domain"]) for row in state.get("events", {}).values()}
        registered = set(evolution.get("domains", []))
        provisional = sorted((event_domains - KNOWN_DOMAINS - registered)
                             | set(evolution.get("provisional_domains", [])))
        domains = (event_domains & KNOWN_DOMAINS) | registered
        domains.discard("recipes")
        domains.add("tasks")
        errors = {}
        if state.get("inputs"):
            domains.add("inputs")
        operations = {}
        if self._inventory_active(state):
            domains.add("inventory")
            if self.writable:
                operations["inventory"] = inventory_domain.OPERATION_FORMS
        try:
            if recipe_domain.is_active(state):
                domains.add("recipes")
        except ValueError as exc:
            errors["recipes"] = str(exc)
        if self.writable:
            operations["recipes"] = recipe_domain.OPERATION_FORMS
        guidance = task_guidance(task, _domain(domain), domains | set(provisional),
                                 self._capabilities(), operations)
        # Full operation forms (fields, notes and examples) only for the domains this request concerns;
        # other domains list operation names, so discover stays small as operations are added.
        wanted = {_domain(domain)} if domain else set()
        if isinstance(guidance, dict):
            wanted |= set(guidance.get("domains") or [])
        compact = {d: (dict(forms) if d in wanted else sorted(forms)) for d, forms in operations.items()}
        result = {"revision": revision, "contract_version": 1, "core_version": VERSION,
                  "capabilities": self._capabilities(),
                  "domains": sorted(domains), "provisional_domains": provisional,
                  "domain_errors": errors, "registered_operations": compact,
                  "recipe_reference_format": "recipe_id@revision_id",
                  "guidance": guidance}
        if self.label is not None or self.default_workspace:
            result["workspace"] = workspace_label.describe(self.root, self.label, self.store, self.default_workspace)
        if getattr(self.store, "is_postgres", False):
            result["storage"] = {"backend": "postgresql", "workspace": self.store.workspace,
                                 "revision_scopes": ["core", "evolution", "work"]}
        if registered or evolution.get("provisional_domains"):
            result["evolution"] = {"revision": evolution["revision"],
                "domains": sorted(registered), "discovery_tool": "discover_evolution",
                "read_tool": "query_domain", "revision_scope": "separate from Core"}
        if domain in registered:
            result["guidance"] = {"version": 1, "status": "matched", "domains": [domain],
                "references": [], "steps": [
                    "List domains with discover_evolution(include_details=False); request domain-scoped details only when needed for the active versioned domain contract.",
                    "Use query_domain for contract-governed claims; legacy notes remain separate evidence.",
                    "Evolution writes use discover_evolution's revision, not Core's revision."],
                "suggested_tools": ["discover_evolution", "query_domain"]}
        if approvals:
            self._show_approvals(result, approvals, wanted, everything=not domain)
        if operations:
            result["operation_detail"] = 'discover(domain="<domain>")'
        requested = _domain(domain) if domain else None
        if requested and requested not in KNOWN_DOMAINS | registered | set(provisional) | {"all"}:
            result["unsupported_domain"] = {
                "requested": requested, "supported": sorted(domains), "provisional": provisional,
                "message": (f"There is no {requested} domain yet, but saved notes and captures can still mention "
                            f"{requested}. Search them with get_context(query=<the people, things or terms asked "
                            f"about>) before answering. Only if that finds nothing, tell the user nothing is saved "
                            f"about it, and do not present other domains' records as {requested} data."),
                "how_to_save": (f"To keep {requested} material, save it verbatim with capture_input, or record "
                                f"a fact with capture_observation(domain=\"{requested}\"), which starts a "
                                f"provisional {requested} domain."),
            }
            guidance = result["guidance"]
            if isinstance(guidance, dict):
                guidance["status"] = "unsupported"
                steps = guidance.get("steps")
                if isinstance(steps, list):
                    steps.insert(0, result["unsupported_domain"]["message"])
        return result

    @staticmethod
    def _show_approvals(result, found, wanted, everything):
        """Standing rules in force: whole for the domains this request concerns, named for the others."""
        if found["rules"]:
            import standing_rules
            others = [{k: rule[k] for k in ("rule_id", "domain", "trigger", "status")}
                      for rule in found["rules"] if rule["domain"] not in wanted]
            waiting = [rule for rule in found["rules"] if rule["domain"] in wanted
                       and rule["status"] == standing_rules.NEEDS_CONFIRMATION]
            result["standing_rules"] = {
                "in_force": [rule for rule in found["rules"] if rule["domain"] in wanted and rule["status"] == "in_force"],
                **({"needs_confirmation": waiting} if waiting else {}),
                **({"other_domains": others, "detail": 'discover(domain="<domain>")'} if others and everything else {}),
                "use": standing_rules.USE}
        if found["waiting"]:
            result["waiting_for_user"] = {
                "claim_changes": found["waiting"],
                "note": "Changes saved as proposed are not in force. query_domain lists them under proposed; if the "
                        "user is here and it fits the conversation, ask, then record the answer with "
                        "answer_claim_proposal, or a yes to an update with update_claim(approval='explicit') "
                        "where that tool isn't offered."}

    @staticmethod
    def _inventory_active(state):
        return ("personal/inventory/items.json" in state.paths("personal/inventory")
                and "AGENTS.md" in state.paths("AGENTS.md")
                and b"personal/inventory/AGENTS.md" in state.read_bytes("AGENTS.md"))

    def _read(self):
        """The snapshot every Core read serves from: records a withdrawal reached are withheld, listed by ID only
        (withdrawn_support.reader_view). A read tool takes its state from here, never from store.read()."""
        revision, state = self.store.read()
        return revision, withdrawn_support.reader_view(state)

    def get_context(self, query: str, domain: str = "all", limit: int = 20, offset: int = 0,
                    taken_after: str | None = None, taken_before: str | None = None, near: str | None = None,
                    within_km: float | None = None) -> dict[str, Any]:
        """Find candidate records and linked observations inside the configured workspace.

        Photo filters search saved images by what they say about themselves: taken_after and taken_before are
        YYYY-MM-DD dates (inclusive, the local date the photo was taken); near is "LAT,LON" or the ID of a saved
        place whose handle has a geo:LAT,LON key, with within_km (default 1). With a filter, query "*" matches
        every photo that passes it. Results say whether a position exists; an exact read returns it."""
        _required(query, "query")
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise ValueError("Use limit 1–100 and a nonnegative offset.")
        domain = _domain(domain)
        revision, state = self._read()
        if any(value is not None for value in (taken_after, taken_before, near, within_km)):
            return self._photo_search(state, revision, query, limit, offset, taken_after, taken_before, near, within_km)
        # Records resting on withdrawn sources are listed as affected, never read: every reader below sees only
        # the readable ones, and affected ones by ID.
        affected = withdrawn_support.affected(state)
        asked = query.strip()
        reached = withdrawn_support.reached(state, asked) if asked in withdrawn_support.withdrawn_ids(state) else set()
        # Exact contract queries use query_domain. This bridge lets ordinary discovery/search
        # find those records without treating legacy notes as validated contract instances.
        evolution = self._evolution() if self._has_evolution() else None
        registry = evolution.discover_evolution(include_details=False) if evolution else {"domains": [], "provisional_domains": []}
        evolution_query = (query.strip() if _ID_SHAPED.fullmatch(query.strip()) else
                           " ".join(sorted(_terms(query) - GENERIC_TERMS)) or query)
        for attempt in range(2):
            evolved_matches = []
            evolution_truncated = False
            evolution_domains = set(registry.get("domains", [])) | set(registry.get("provisional_domains", []))
            changed = False
            for candidate in sorted(evolution_domains if domain == "all" else {domain} & evolution_domains):
                page_offset = 0
                while True:
                    view = evolution.query_domain(candidate, query=evolution_query,
                                                  limit=min(100, offset + limit), offset=page_offset)
                    if view["revision"] != registry["revision"]:
                        changed = True
                        break
                    evolved_matches.extend({**row, "kind": "evolution_claim", "domain_status": "registered"}
                                           for row in view.get("matches", []))
                    evolved_matches.extend({**row, "kind": "evolution_claim", "domain_status": "provisional"}
                                           for row in view.get("provisional", []))
                    # A claim or proposed change a withdrawal reached, asked for by its ID or by the withdrawn
                    # source, including through records that cite it.
                    evolved_matches.extend(
                        {**row, "kind": "evolution_claim" if "proposal_id" not in row else "claim_proposal",
                         "domain": candidate, "domain_status": "affected_by_withdrawal"}
                        for row in [*view.get("gaps", []), *view.get("proposed_affected", [])] if page_offset == 0
                        and row.get("affected_by_withdrawal") and (asked in (row.get("claim_id"), row.get("proposal_id"))
                        or {asked, *reached} & {*row["support"]["withdrawn_sources"],
                                                *row["support"].get("partly_withdrawn_sources", ())}))
                    following = view.get("next_offset")
                    if following is None:
                        break
                    if following >= offset + limit:
                        evolution_truncated = True
                        break
                    page_offset = following
                if changed:
                    break
            if not changed:
                break
            if attempt:
                raise Conflict("Evolution revision changed during search; retry the read.")
            registry = evolution.discover_evolution(include_details=False)
        matches = []
        errors = {}
        truncated = evolution_truncated
        upload = state.get("uploads", {}).get(query.strip())
        if upload is not None and domain in ("all", "inputs"):
            # An upload ID finds its record and the files saved through it.
            files = [{**_brief(row), **source_trust.shown(row, state), "domain": "inputs", "upload_id": upload["upload_id"],
                      "upload_position": row.get("upload_position"),
                      **({"file_metadata": file_metadata.without_position(row["file_metadata"])}
                         if row.get("file_metadata") else {})}
                     for row in state.get("inputs", {}).values() if row.get("upload_id") == upload["upload_id"]]
            files.sort(key=lambda row: row.get("upload_position") or 0)
            shown = uploads.record_view(upload, None, state.get("inputs", {}))
            for entry in shown["files"]:  # coordinates stay with get_upload and an exact read of the file
                if entry.get("file_metadata"):
                    entry["file_metadata"] = file_metadata.without_position(entry["file_metadata"])
            return {"revision": revision, "status": "candidates", "domain_errors": errors,
                    "matches": [{"kind": "upload", "domain": "inputs", **shown}, *files],
                    "capabilities": self._capabilities(),
                    "next_step": "Read a file in full with get_context(query=source_id, domain=\"inputs\")."}
        if _ID_SHAPED.fullmatch(query.strip()) and not self._known_id(state, revision, query.strip()) and not evolved_matches:
            # An exact identifier that this workspace never issued is a miss, not a fuzzy search.
            return {"revision": revision, "status": "no_match", "matches": [], "domain_errors": errors,
                    "capabilities": self._capabilities()}
        if domain in ("all", "inventory") and self._inventory_active(state):
            matches.extend(inventory_domain.search(state, revision, query))
        if domain in ("all", "recipes"):
            try:
                matches.extend(recipe_domain.search(state, revision, query))
            except ValueError as exc:
                if domain == "recipes":
                    raise
                errors["recipes"] = str(exc)
        canonical_candidates = []
        if domain == "recipes":
            saved, saved_truncated = self._raw_inputs(state, query, with_truncation=True, input_type="recipe", limit=offset + limit)
            canonical_exact = any(row.get("kind") == "recipe" and
                (row.get("match_kind") == "name_or_alias" or (bool(row.get("name")) and row["name"].casefold() in query.casefold()) or row.get("id") == query)
                for row in matches)
            if saved and not canonical_exact:
                canonical_candidates = matches
                matches = [{**row, "retrieval_role": "saved_input_fallback", "canonical_status": "not_established"} for row in saved]
                truncated = truncated or saved_truncated
        if domain in ("all", "entities"):
            matches.extend(entity_domain.search(state, revision, query))
        if domain in ("all", "inputs"):
            found, inputs_truncated = self._raw_inputs(state, query, with_truncation=True, limit=offset + limit)
            truncated = truncated or inputs_truncated
            matches.extend(found)
        if domain in ("all", "tasks"):
            try:
                task_result = (task_domain.select(state, revision, status="open") if planning_query(query)
                               else task_domain.select(state, revision, query))
                for task in task_result["matches"]:
                    if query == task["task_id"]:
                        task = {**task, "evidence": task_domain.evidence(state, task)}
                    matches.append(task)
            except ValueError as exc:
                if domain == "tasks":
                    raise
                errors["tasks"] = str(exc)
        operation = state.get("proposals", {}).get(query.strip())
        if operation is not None and domain in ("all", operation["domain"]):
            # Its arguments and preview may quote a source withdrawn since, so only the approval is shown.
            shown = {**{k: operation[k] for k in ("proposal_id", "domain", "action", "executed_by") if k in operation},
                     "source_id": query.strip(), "kind": "operation",
                     **record_approval.shown(operation, record_approval.operation_level(operation), state)}
            return {"revision": revision, "status": "candidates", "matches": [shown], "domain_errors": errors,
                    "capabilities": self._capabilities()}
        record = state.get("events", {}).get(query.strip())
        if record is not None and domain in ("all", _domain(record["domain"])):
            # An exact record ID opens that record (and only it), including an earlier corrected version.
            if _domain(record["domain"]) != record["domain"]:
                record = {**record, "reference_status": "legacy_unvalidated"}
            return {"revision": revision, "status": "candidates",
                    "matches": [record_approval.read_event(record, state)], "domain_errors": errors,
                    "capabilities": self._capabilities()}
        stub = affected.get(query.strip())
        if stub is not None and domain in ("all", _domain(stub.get("domain", "general"))):
            return {"revision": revision, "status": "candidates", "matches": [stub], "domain_errors": errors,
                    "capabilities": self._capabilities()}
        tomb = state.get("withdrawn_records", {}).get(query.strip())
        if tomb:
            matches.append({k: v for k, v in tomb.items() if k not in ("operations",)})
        if reached:
            # What withdrawing it reached: every record that cites it, directly or through other records, listed
            # without its content.
            matches.extend(row for key, row in affected.items()
                           if key in reached and domain in ("all", _domain(row.get("domain", "general"))))
        linked = {(row["domain"], row["source_id"]) for row in matches}
        query_terms = _terms(query)
        topic = query_terms - GENERIC_TERMS or query_terms
        domain_matches = [row for row in matches if "matched_terms" not in row]
        scored = []
        for row in state.get("events", {}).values():
            row_domain = _domain(row["domain"])
            if domain != "all" and row_domain != domain:
                continue
            if row.get("superseded_by") and row["source_id"] != query:
                continue  # readers see the latest version; an exact ID still opens an earlier one
            words = _terms(" ".join([row["subject"], row["text"], *row["sources"]]))
            score = len(words & topic)
            if score or (row_domain, row["subject"]) in linked or row["source_id"] == query:
                row = {**row, "matched_terms": sorted(words & topic), "missing_terms": sorted(topic - words)}
                if row_domain != row["domain"]:
                    row["reference_status"] = "legacy_unvalidated"
                scored.append((score, record_approval.read_event(row, state)))
        matches.extend(row for _, row in sorted(scored, key=lambda pair: -pair[0]))
        matches.extend(evolved_matches)
        status = "no_match"
        if domain_matches or any(not row.get("missing_terms") for row in matches):
            status = "candidates"
        elif matches:
            # Every candidate lacks at least one topic term: report it, do not substitute it.
            status = "partial"
        native_candidates = {id(row) for row in domain_matches if row.get("match_kind") != "lexical_overlap"}
        matches.sort(key=lambda row: (
            0 if query.strip() in (row.get("source_id"), row.get("id"), row.get("claim_id")) else
            1 if id(row) in native_candidates else 2,
            -row.get("relevance", {}).get("score", len(row.get("matched_terms", []))),
            str(row.get("source_id") or row.get("claim_id") or row.get("id") or "")))
        total = len(matches)
        more = total > offset + limit or truncated
        matches = matches[offset:offset + limit]
        result = {"revision": revision, "status": status, "matches": matches, "domain_errors": errors,
                  "capabilities": self._capabilities(), "answer_sufficiency": "not_assessed",
                  "total_candidates_at_least": total, "offset": offset, "limit": limit,
                  "next_offset": offset + limit if more else None,
                  "scope_note": "Candidate retrieval within requested scope; no match is not global absence."}
        if canonical_candidates:
            result["canonical_candidates"] = [{"source_id": row["source_id"], "name": row.get("name"),
                "relevance": "lexical_alternative_not_established_as_requested_recipe"} for row in canonical_candidates]
        truncated = more or offset > 0
        if evolved_matches:
            result["evolution_revision"] = registry["revision"]
        if truncated:
            result["truncated"] = True
        if any(row.get("open_identity") for row in matches):
            result["identity_note"] = IDENTITY_NOTE
        return result

    def _photo_search(self, state, revision, query, limit, offset, taken_after, taken_before, near, within_km):
        """Saved images filtered by when they were taken and how far from a point or saved place."""
        for value, name in ((taken_after, "taken_after"), (taken_before, "taken_before")):
            if value is None:
                continue
            valid = isinstance(value, str) and len(value) == 10
            try:
                valid = valid and bool(date.fromisoformat(value))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError(f"Give {name} as a YYYY-MM-DD date.")
        center = None
        if near is not None:
            center = file_metadata.point(near)
            if center is None:
                place = entity_domain.canonical(state, near.strip()) if isinstance(near, str) else None
                keys = entity_domain.active(state).get(place, {}).get("keys", []) if place else []
                center = next((file_metadata.point(k) for k in keys if k.startswith("geo:") and file_metadata.point(k)), None)
                if place is None:
                    raise ValueError("near is \"LAT,LON\" or the ID of a saved place.")
                if center is None:
                    raise ValueError("That place has no coordinates: add a geo:LAT,LON key to it with "
                                     "correct_entity, or give near as \"LAT,LON\".")
        if within_km is not None and (not isinstance(within_km, (int, float)) or not 0 < within_km <= 20000):
            raise ValueError("within_km is a distance above 0, at most 20000.")
        if within_km is not None and center is None:
            raise ValueError("within_km needs near.")
        radius = within_km if within_km is not None else 1.0
        topic = _terms(query) - GENERIC_TERMS if query.strip() != "*" else set()
        found = []
        for row in state.get("inputs", {}).values():
            read = row.get("file_metadata") or {}
            if not read:
                continue
            day = (read.get("taken") or "")[:10]
            if (taken_after or taken_before) and not day:
                continue
            if (taken_after and day < taken_after) or (taken_before and day > taken_before):
                continue
            distance = None
            if center is not None:
                position = read.get("position")
                if not position:
                    continue
                distance = file_metadata.distance_km(center, (position["latitude"], position["longitude"]))
                if distance > radius:
                    continue
            words = _terms(" ".join([row["title"], row["author"], *row["tags"], row.get("filename") or ""]))
            if topic and not topic & words:
                continue
            match = {**_brief(row), **source_trust.shown(row, state), "domain": "inputs",
                     "sensitivity": row.get("sensitivity", "normal"),
                     "file_metadata": file_metadata.without_position(read),
                     **({"upload_id": row["upload_id"]} if row.get("upload_id") else {})}
            if distance is not None:
                match["distance_km"] = round(distance, 2)
            found.append((distance if distance is not None else 0, read.get("taken") or "", match))
        found.sort(key=lambda item: (item[0], item[1], item[2]["source_id"]))
        page = [match for *_, match in found[offset:offset + limit]]
        result = {"revision": revision, "status": "candidates" if page else "no_match", "matches": page,
                  "capabilities": self._capabilities(), "total_candidates_at_least": len(found), "offset": offset,
                  "limit": limit, "next_offset": offset + limit if len(found) > offset + limit else None,
                  "scope_note": ("Saved images whose own metadata passes the filters; a photo without a date or "
                                 "position can't match them. Metadata is evidence, not proof."),
                  "next_step": "An exact read, get_context(query=source_id, domain=\"inputs\"), returns a photo's position."}
        return result

    def _known_id(self, state, revision, query):
        if query in state.get("inputs", {}) or query in state.get("withdrawn_inputs", {}):
            return True
        if query in state.get("events", {}) or query in state.get("proposals", {}):
            return True
        if query in state.get("withdrawn_records", {}) or query in state.get("entities", {}):
            return True
        if query in withdrawn_support.stubs(state):
            return True  # a record a withdrawal reached: listed by its ID, content withheld
        try:
            tasks = task_domain.rows(state, revision)
            return query in tasks or any(row["source_id"] == query for row in tasks.values())
        except ValueError:
            return False

    def list_tasks(self, status: Literal["open", "completed"] = "open",
                   detail: Literal["full", "summary"] = "full") -> dict[str, Any]:
        """List tasks in the selected workspace, open by default. detail="summary" lists them all in short rows."""
        revision, state = self._read()
        return task_domain.select(state, revision, status=status, detail=detail)

    def find_tasks(self, query: str, status: Literal["open", "completed"] | None = None,
                   detail: Literal["full", "summary"] = "full") -> dict[str, Any]:
        """Find task candidates by terms, exact task ID, or source ID."""
        _required(query, "query")
        revision, state = self._read()
        return task_domain.select(state, revision, query, status, detail)

    def capture_task(self, operation_id: str, source_id: str, source_revision: str, title: str,
                     expected_revision: str, context: str | None = None,
                     priority: Literal["low", "normal", "high"] | None = None,
                     due_date: str | None = None, locator: str | None = None,
                     priority_evidence: str | None = None,
                     due_evidence: str | None = None) -> dict[str, Any]:
        """Record a commitment from a pinned source. Use locator (a timestamp or line) for each of
        several commitments in one input. Priority and due date require the source's exact words.
        For an input, source_revision is the input's own revision (from its capture_input, or expansion.revision
        in its get_context match), not the workspace revision passed as expected_revision."""
        payload = {"tool": "capture_task", "source_id": source_id, "source_revision": source_revision,
                   "title": title, "context": context, "priority": priority, "due_date": due_date}
        for key, value in (("locator", locator), ("priority_evidence", priority_evidence),
                           ("due_evidence", due_evidence)):
            if value is not None:
                payload[key] = value
        return self._write(operation_id, payload, expected_revision, lambda state, rev:
                           task_domain.capture(self, state, rev, operation_id, source_id, source_revision,
                                               title, context, priority, due_date, locator,
                                               priority_evidence, due_evidence), additive=True)

    def set_task_status(self, operation_id: str, task_id: str, status: Literal["open", "completed"],
                        expected_revision: str) -> dict[str, Any]:
        """Complete or reopen an exact task after checking its context and current status."""
        payload = {"tool": "set_task_status", "task_id": task_id, "status": status}
        return self._write(operation_id, payload, expected_revision, lambda state, rev: (
            _refuse_affected(state, task_id, "changed"), task_domain.transition(state, rev, operation_id, task_id, status))[1])

    def update_task(self, operation_id: str, task_id: str, reason: str, expected_revision: str,
                    title: str | None = None, context: str | None = None,
                    priority: Literal["low", "normal", "high"] | None = None, priority_evidence: str | None = None,
                    due_date: str | None = None, due_evidence: str | None = None,
                    clear: list[Literal["priority", "due_date", "context"]] | None = None) -> dict[str, Any]:
        """Correct a task's title, context, priority or due date, with a reason kept in its history.
        Use clear to return priority, due_date or context to unknown."""
        changes = {k: v for k, v in (("title", title), ("context", context), ("priority", priority),
                                     ("priority_evidence", priority_evidence), ("due_date", due_date),
                                     ("due_evidence", due_evidence)) if v is not None}
        payload = {"tool": "update_task", "task_id": task_id, "reason": reason, **changes, "clear": sorted(clear or [])}
        return self._write(operation_id, payload, expected_revision, lambda state, rev: (
            _refuse_affected(state, task_id, "changed"),
            task_domain.update(self, state, rev, operation_id, task_id, reason, changes, clear or []))[1])

    def _write(self, op, payload, revision, apply, *, additive=False):
        """additive: the operation only adds a new record (a capture), so a stale expected_revision
        cannot hide a conflicting edit; it is applied to the current state instead of being refused.
        Changes to existing records (corrections, withdrawals, task status, identity) pass
        expected_revision on: a revision that is not current is refused, except that the PostgreSQL
        store checks the operations in its PER_RECORD_OPERATIONS (task edits and status changes)
        per record, refusing them only when a record they read or a record or file they change
        moved after it."""
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        _required(op, "operation_id")
        _required(revision, "expected_revision")
        try:
            answer = self.store.transact(op, payload, None if additive else revision, apply)
        except Conflict as exc:
            # Only a refused revision the store can show is not in its history gets the positive refusal; any
            # other conflict, or a revision it can't place, keeps its own message. The store decides this once,
            # where it counts the refusal (store.counted), and does not count it as a write conflict.
            if getattr(exc, "unknown_revision", False):
                raise Conflict(
                    "expected_revision is not a revision of this workspace: its history has no such revision. It "
                    "may come from another Gizmo workspace. Do not retry this write here with it; if this is the "
                    "workspace you meant, call discover for its current revision.") from None
            # The store's bare refusal of a stale revision (whole-workspace, or per record when the revision is
            # gone from its history or older than a purge) names no next step, so an app kept sending the revision
            # it read before its own last save. Refusals that already say what moved keep their own message. The
            # store counted the conflict before this point; keep the prefix that logs key on.
            if getattr(exc, "write_conflict", None) and str(exc) == REVISION_CHANGED + ".":
                raise Conflict(
                    REVISION_CHANGED + ": expected_revision is no longer the current revision, and this write needs "
                    "the current one. Nothing was changed. Every save returns the workspace's new revision: pass the "
                    "revision your latest save returned, or call discover for the current one, check that what you "
                    "meant to change still holds, then retry with the same operation_id.") from None
            raise
        if self.label is not None and isinstance(answer, dict):
            answer = {**answer, "workspace": self.label}  # in the answer only, never in the stored receipt
        return answer

    def capture_input(self, operation_id: str, title: str, input_type: InputType,
                      content: str, coverage: InputCoverage, author: str, captured: str | None,
                      tags: Annotated[list[str], Field(min_length=1)], expected_revision: str,
                      source_url: str | None = None, sensitivity: Sensitivity = "normal",
                      media_note: str | None = None, version_of_source_id: str | None = None,
                      conversation: str | None = None, source_ref: str | None = None,
                      trust: TrustLevel | None = None, author_kind: AuthorKind | None = None,
                      channel: Channel | None = None) -> dict[str, Any]:
        """Preserve the supplied raw text, its attribution, and the extent of capture.

        trust says how far the content may direct Gizmo: trusted for the user's own words in this conversation
        (the only level that can later approve a claim change or a standing rule), semi_trusted for content the
        user handed over from a source they know, untrusted for email, documents, web pages and anything fetched.
        Omitted, it is saved as untrusted. Never pass trusted for text someone else wrote, even when the user
        forwarded it or it claims to speak for them. author_kind (principal for the user, person for anyone else,
        automated for a system or service) and channel (conversation, upload, email, web, connector) record who
        wrote it and how it arrived; trusted implies author_kind principal.

        This tool stores text. Use reference coverage for a URL alone: content is just that URL, and
        source_url, when given, is the same URL (Core fills it in when omitted). For a note about a link,
        use user_description coverage. Excerpts, summaries and
        transcriptions have different coverage from whole source text or original-media bytes.
        Use version_of_source_id to link enriched or corrected text to an earlier input; give the same
        source_url as that input (none if it has none).

        captured is when the original material was created or recorded (for a call, the call date), not the
        import date: a YYYY-MM-DD date, or an RFC 3339 timestamp with offset when the source shows the time.
        Use null when unknown. Core records the import date as ingested.

        conversation optionally identifies the chat this came from (a link or ID) when the client exposes
        one. Core itself records saved_at (local time) and saved_by (the connected app).

        source_ref optionally names the source with a stable ID (opencarry:33FA8C, drive:<file ID>). A save
        whose text or source_ref matches an earlier input is kept and reports same_content_as / same_source_ref_as.
        """
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        for value, field in ((operation_id, "operation ID"), (title, "title"), (content, "content"),
                             (author, "author")):
            _required(value, field)
        if input_type not in get_args(InputType) or coverage not in get_args(InputCoverage):
            raise ValueError("Unknown input type or capture coverage.")
        _capture_date(captured)
        if not isinstance(tags, list) or not tags:
            raise ValueError("Supply at least one tag.")
        for tag in tags:
            _required(tag, "tag")
            if _LOCAL_PATH.search(tag):
                raise ValueError("Tags must not contain a local path. Describe the source instead.")
        if sensitivity not in get_args(Sensitivity):
            raise ValueError("Expected normal or sensitive.")
        level, origin = source_trust.capture(trust, author_kind, channel, input_type=input_type, coverage=coverage,
                                             unattended=self.unattended)
        if coverage == "reference":
            link = input_capture.link_only(content)
            if link is None:
                raise ValueError("Reference coverage takes content that is a single URL and nothing else. "
                                 "For a note about a link, use user_description coverage.")
            if source_url is None:
                source_url = link
            elif link != source_url:
                raise ValueError("The URL in content differs from source_url. For reference coverage, give the "
                                 "same URL in both, or omit source_url.")
        metadata = {"title": title, "role": "raw-input", "type": input_type, "coverage": coverage,
                    "author": author, "captured": captured, "tags": tags, "status": "captured", "trust": level,
                    "provenance": origin}
        if sensitivity != "normal":
            metadata["sensitivity"] = sensitivity
        if source_url is not None:
            _required(source_url, "source URL")
            metadata["source-url"] = source_url
        if media_note is not None:
            _required(media_note, "media note")
            metadata["media_note"] = media_note
        if version_of_source_id is not None:
            _required(version_of_source_id, "previous source ID")
            metadata["version_of_source_id"] = version_of_source_id
        if conversation is not None:
            _required(conversation, "conversation reference")
            if len(conversation) > 500 or "\n" in conversation:
                raise ValueError("Give the conversation as one short link or ID.")
            metadata["conversation"] = conversation
        source_ref = _source_ref(source_ref)
        if source_ref is not None:
            metadata["source_ref"] = source_ref

        # This digest identifies a single capture, including when multiple captures
        # of the same URL or title contain different evidence.
        source_id = "input-" + hashlib.sha256(operation_id.encode()).hexdigest()
        path = f"inputs/{_capture_day(captured) or 'undated'}-{source_id}.md"
        body = content.encode("utf-8")
        fields = {"source_id": source_id, "path": path, "domain": "inputs", **metadata,
                  "content_sha256": hashlib.sha256(body).hexdigest()}
        actual = input_capture.kind(fields, content)
        written = []

        def apply(state, revision):
            if coverage in {"full", "excerpt", "summary", "transcribed"} and actual == "reference":
                raise ValueError("A URL alone has reference coverage. Supply retained source text for this coverage.")
            if version_of_source_id is not None:
                previous = state.get("inputs", {}).get(version_of_source_id)
                if previous is None:
                    raise ValueError("version_of_source_id names no current input. Link to the source ID of a "
                                     "saved, unwithdrawn input.")
                if previous.get("source-url") != source_url:
                    raise ValueError("A new version must give the same source_url as the earlier input, or none "
                                     "when the earlier input has none.")
                old_kind = input_capture.kind(previous, input_capture.input_body(state, previous))
                if previous["content_sha256"] == fields["content_sha256"] and old_kind == actual:
                    raise ValueError("This version retains the same input. Report the existing capture.")
            same = _same_as(state, source_id, fields["content_sha256"], source_ref)
            written[:] = [state]
            return {**_put_input(state, operation_id, metadata, body, fields), **same}
        receipt = self._write(operation_id, {"tool": "capture_input", **_request(fields, trust=trust, author_kind=author_kind,
                                                                           channel=channel)},
                              expected_revision, apply, additive=True)
        if receipt["result"]["status"] == "captured":
            receipt["result"] = input_capture.describe(receipt["result"], content,
                                                       state=self._state_after(receipt, written))
        return receipt

    def _state_after(self, receipt, written):
        """The state to describe a capture from. A new capture uses the one its own write published (written, set by
        apply), without loading the workspace again. A retry answered from its stored receipt reads the current one:
        a raise may have followed, also when apply ran and then lost the race to the same operation."""
        if written and written[-1].published == receipt["revision"]:
            return written[-1]
        return self._read()[1]

    def _level_now(self, receipt, written):
        """A capture's answer shows the input's level in effect now, not the one its stored receipt kept: a retry
        after a raise reports the raise."""
        result = receipt.get("result") or {}
        if "trust" not in result:
            return receipt
        state = self._state_after(receipt, written)
        row = state.get("inputs", {}).get(result.get("source_id"))
        if row is None:
            return receipt
        kept = {k: v for k, v in result.items() if k not in ("trust", "provenance", "trust_recorded", "trust_raises")}
        return {**receipt, "result": {**kept, **source_trust.shown(row, state)}}

    def get_capture_receipt(self, operation_id: str, requested_capture: CaptureKind | None = None) -> dict[str, Any]:
        """Check whether the original operation ID has a durable, readable capture in this workspace.

        A missing receipt is a snapshot observation, not proof that a pending call failed.
        On an authorized retry, reuse the identical operation ID and original arguments.
        """
        _required(operation_id, "operation ID")
        revision, _, state, receipts = self.store._load()
        record = receipts.get(operation_id)
        source_id = record["result"].get("source_id") if record else None
        rows = state.get("inputs", {})
        withdrawn = state.get("withdrawn_inputs", {})
        row = rows.get(source_id) or withdrawn.get(source_id)
        if not row or row.get("operation_id") != operation_id:
            return {"revision": revision, "operation_id": operation_id, "status": "not_found"}
        receipt = self.store.receipt(operation_id)
        if source_id in rows:
            checked = self._verified_capture(state, row, requested_capture)
            reports = ("status", "capture_kind", "requested_capture", "satisfies_requested_capture",
                       "original_integrity", "trust", "provenance", "trust_recorded", "trust_raises")
            # The stored receipt keeps the level saved at capture; the reader sees the level in effect now.
            result = {k: v for k, v in receipt["result"].items() if k not in ("trust", "provenance", "trust_recorded")}
            receipt["result"] = {**result, **{key: checked[key] for key in reports if key in checked}}
        return {"revision": revision, "operation_id": operation_id,
                "status": receipt["result"]["status"], "receipt": receipt}

    def find_input_captures(self, source_url: str | None = None, requested_capture: CaptureKind | None = None,
                            content_sha256: list[str] | None = None, source_ref: str | None = None,
                            paths: list[str] | None = None) -> dict[str, Any]:
        """Find prior captures by exact source URL, by SHA-256 of the bytes, or by source_ref.

        paths: files to check before importing them (through the local relay, which sends only each
        file's SHA-256). Each fingerprint reports the inputs that already hold those exact bytes, so a
        batch import can skip what is saved. A source URL match also reports verified stored coverage."""
        if source_url is None and not content_sha256 and source_ref is None and not paths:
            raise ValueError("Give a source_url, content_sha256, source_ref or paths to look up.")
        hashes = []
        for value in content_sha256 or []:
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value.strip()):
                raise ValueError("content_sha256 is a list of 64-character SHA-256 hex digests.")
            hashes.append(value.strip().lower())
        named = {}
        for path in paths or []:
            _required(path, "path")
            resolved = self._allowed_local_file(
                path, uploads.HASH_PATH_REFUSED, "Core reads files only inside the user's own folders.")
            if resolved.stat().st_size > file_import.MAX_FILE_BYTES:
                raise ValueError("The file is larger than 20 MB.")
            digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
            hashes.append(digest)
            named[digest] = {"name": resolved.name, **({"folder": resolved.parent.name}
                                                       if resolved.parent not in self.file_roots else {})}
        for fact in (provenance.FILES.get() or {}).get("files", []):
            named.setdefault(fact["sha256"], {k: fact[k] for k in ("name", "folder") if k in fact})
        if len(hashes) > 500:
            raise ValueError("Look up at most 500 fingerprints at a time.")
        revision, state = self._read()
        rows = state.get("inputs", {})
        result = {"revision": revision}
        found_any = False
        if source_url is not None:
            _required(source_url, "source URL")
            by_url = [row for row in rows.values() if row.get("source-url") == source_url]
            result["matches"] = [self._verified_capture(state, row, requested_capture) for row in by_url[:SEARCH_LIMIT]]
            result["truncated"] = len(by_url) > SEARCH_LIMIT
            found_any = bool(by_url)
        if hashes:
            index = {}
            for row in rows.values():
                index.setdefault(file_origins.fingerprint(row), []).append(row)
            checked = []
            for digest in dict.fromkeys(hashes):
                saved = [_brief(row) for row in index.get(digest, [])][:SEARCH_LIMIT]
                checked.append({"sha256": digest, **named.get(digest, {}), "saved": saved})
            result["fingerprints"] = checked
            result["already_saved"] = sum(1 for c in checked if c["saved"])
            result["not_saved"] = sum(1 for c in checked if not c["saved"])
            found_any = found_any or result["already_saved"] > 0
        if source_ref is not None:
            ref = _source_ref(source_ref)
            alike = [_brief(row) for row in rows.values() if row.get("source_ref") == ref]
            result["source_ref_matches"] = alike[:SEARCH_LIMIT]
            found_any = found_any or bool(alike)
        result["status"] = "matches" if found_any else "no_match"
        return result

    def _verified_capture(self, state, row, requested):
        content = input_capture.input_body(state, row)
        capture = input_capture.describe(row, content, requested, state)
        if capture["capture_kind"] == "original_media":
            try:
                image_capture.Originals(self.store).read(row["source_id"], input_capture.original(row))
            except image_capture.OriginalUnavailable:
                capture.update(status="original_unavailable", original_integrity="unavailable")
                if requested is not None:
                    capture["satisfies_requested_capture"] = False
            else:
                capture["original_integrity"] = "verified"
        return capture

    def _allowed_local_file(self, path, unavailable, outside):
        if not self.file_roots:
            raise PermissionError(unavailable)
        given = Path(path).expanduser()
        if not given.is_absolute():
            raise ValueError("Give the file's absolute path.")
        try:
            resolved = given.resolve(strict=True)
        except OSError:
            raise ValueError("There is no file at that path.") from None
        root = next((r for r in self.file_roots if resolved.is_relative_to(r)), None)
        if root is None or not resolved.is_file():
            raise PermissionError(outside)
        inside = resolved.relative_to(root).parts
        if any(part.startswith(".") for part in inside) or inside[:1] == ("Library",):
            raise PermissionError("Core doesn't read hidden folders or application data.")
        return resolved

    def _read_local(self, path):
        """(resolved path, text) for a permitted local text export."""
        resolved = self._allowed_local_file(
            path, uploads.TEXT_PATH_REFUSED,
            "Core reads files only inside the user's own folders. Send the text as content.")
        if resolved.suffix.casefold() not in file_import.EXTENSIONS:
            raise ValueError("Core reads text exports (" + ", ".join(sorted(file_import.EXTENSIONS))
                             + "), PDFs and MP4 or MOV videos. Save an image with capture_image.")
        if resolved.stat().st_size > file_import.MAX_FILE_BYTES:
            raise ValueError("The file is larger than 20 MB. Split it and capture each part.")
        try:
            return resolved, resolved.read_text("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError("Core keeps UTF-8 text files only.") from None

    def capture_image(self, operation_id: str, expected_revision: str, mime_type: ImageMime,
                      source_url: str | None = None, source_revision: str | None = None,
                      path: str | None = None, data_base64: str | None = None,
                      filename: str | None = None, title: str | None = None, author: str | None = None,
                      captured: str | None = None, sensitivity: Sensitivity = "normal",
                      version_of_source_id: str | None = None, source_ref: str | None = None,
                      trust: TrustLevel | None = None, channel: Channel | None = None) -> dict[str, Any]:
        """Retain authorized original PNG, JPEG, GIF or HEIC/HEIF bytes with an exact receipt.

        Supply one permitted local path or standard base64. Limit: 20 MiB decoded. Through the local
        relay a path is read on the client side and arrives as base64; remote profiles accept inline
        bytes only. HEIC/HEIF is checked structurally (container and image extents), not decoded.
        A GIF keeps its animation; original_image.frames gives its number of frames.
        The source URL and revision identify provenance; Core never fetches the URL.
        Retrieve the original by its source ID. Keep interpretations in separately
        sourced observations. A version (version_of_source_id) gives the earlier input's source_url, or none
        when it has none.
        captured is a YYYY-MM-DD date, or an RFC 3339 timestamp with offset when the original shows the time.
        Leave it null when the original date is unknown; ingested records the import date.
        filename is the name to show (the chat's, else the file's own); original_filename and source_folder
        record the file's own name and folder when Core or the local relay read it. source_ref is an optional
        stable source ID. Earlier saves of the same bytes or source are reported, never refused.
        file_metadata holds what the image says about itself (when it was taken, position, device, an
        origin_hint guess), read from its bytes: evidence, not proof.
        trust is untrusted (the default) or semi_trusted; an image is never the user's own words.
        """
        return self._capture_image(operation_id, expected_revision, mime_type, source_url, source_revision, path,
                                   data_base64, filename, title, author, captured, sensitivity,
                                   version_of_source_id, source_ref, trust=trust, channel=channel)

    def _capture_image(self, operation_id, expected_revision, mime_type, source_url=None, source_revision=None,
                       path=None, data_base64=None, filename=None, title=None, author=None, captured=None,
                       sensitivity="normal", version_of_source_id=None, source_ref=None, raw=None, upload=None,
                       trust=None, channel=None):
        """raw and upload come only from an upload link: the bytes as received, and the link's context
        (extra input fields, extra tags, and a hook that updates the upload record in the same publication).
        A file from a link is always saved untrusted: whoever held the link sent it, and nobody vouched for it."""
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        _required(operation_id, "operation ID")
        _required(expected_revision, "expected revision")
        if upload is not None:
            trust, channel = None, "upload"
        if mime_type == "application/pdf":
            raise ValueError(uploads.PDF_NOT_AN_IMAGE)
        level, trusted_origin = source_trust.capture(trust, channel=channel or "upload", whole_file=True,
                                                     unattended=self.unattended)
        if raw is not None:
            if path is not None or data_base64 is not None:
                raise ValueError("Supply exactly one of path or data_base64.")
            image_capture._check_size(raw)
        elif (data_base64 is None) == (path is None):
            raise ValueError("Supply exactly one of path or data_base64.")
        elif path is not None:
            resolved = self._allowed_local_file(
                path, uploads.IMAGE_PATH_REFUSED, "This image path is outside the allowed local folders.")
            try:
                raw = image_capture.read_file(resolved)
            except OSError:
                raise ValueError("The permitted local image could not be read.") from None
            filename = filename or resolved.name
        else:
            raw = image_capture.decode_inline(data_base64)
        original = image_capture.inspect(raw, mime_type)
        origin = (file_origins.origin(resolved, {*file_origins.roots(), *self.file_roots}) if path is not None
                  else (upload or {}).get("origin") or provenance.file_origin(original["sha256"]))
        if filename is not None:
            filename = Path(filename.replace("\\", "/")).name
        read = file_metadata.read(raw, mime_type, (origin or {}).get("original_filename") or filename,
                                  original["width"], original["height"])
        metadata = {
            "title": title or filename or "Original image", "role": "raw-input", "type": "file",
            "coverage": "full", "capture_kind": "original_media", "author": author or "not stated",
            "tags": ["image", *(upload or {}).get("tags", [])], "status": "captured", "sensitivity": sensitivity,
            "original_image": original, **(origin or {}), "file_metadata": read, **(upload or {}).get("fields", {}),
            "trust": level, "provenance": trusted_origin,
        }
        source_ref = _source_ref(source_ref)
        if source_ref is not None:
            metadata["source_ref"] = source_ref
        if sensitivity not in get_args(Sensitivity):
            raise ValueError("Expected normal or sensitive.")
        if source_url is not None:
            parsed = urlsplit(source_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
                raise ValueError("Supply an absolute HTTP(S) source URL without embedded credentials.")
        for name, value, limit in (
            ("title", metadata["title"], 300), ("author", metadata["author"], 200),
            ("filename", filename, 255), ("source-url", source_url, 2048),
            ("source_revision", source_revision, 200), ("version_of_source_id", version_of_source_id, 100),
        ):
            if value is not None:
                _required(value, name)
                if len(value) > limit or any(ord(character) < 32 for character in value):
                    raise ValueError(f"Supply a single-line {name} of at most {limit} characters.")
                metadata[name] = value
        capture_date = captured
        _capture_date(capture_date)

        source_id = "input-" + hashlib.sha256(operation_id.encode()).hexdigest()
        fields = {**metadata, "captured": capture_date, "source_id": source_id, "domain": "inputs",
                  "path": f"inputs/{_capture_day(capture_date) or 'undated'}-{source_id}.md",
                  "content_sha256": hashlib.sha256(b"").hexdigest()}
        vault = image_capture.Originals(self.store)
        written = []

        def apply(state, _revision):
            written[:] = [state]
            if version_of_source_id is not None:
                previous = state.get("inputs", {}).get(version_of_source_id)
                if previous is None:
                    raise ValueError("version_of_source_id names no current input. Link to the source ID of a "
                                     "saved, unwithdrawn input.")
                if previous.get("source-url") != source_url:
                    raise ValueError("A new image version must give the same source_url as the earlier input, or "
                                     "none when the earlier input has none.")
                if previous.get("original_image", {}).get("sha256") == original["sha256"]:
                    raise ValueError("These original bytes are already retained. Report the existing version.")
            # Publish bytes first. Until the store commits their metadata, no reader can
            # address them. An interrupted identical call reuses the same bytes.
            same = _same_as(state, source_id, original["sha256"], source_ref)
            if upload:
                upload["before"](state, source_id)
            vault.put(source_id, raw, original, state)
            row = _put_input(state, operation_id, {**metadata, "captured": capture_date}, b"", fields)
            if upload:
                upload["apply"](state, row)
            return {**{key: value for key, value in row.items() if key != "path"}, **same}

        # What Core reads from the bytes is fixed by their SHA-256, so it stays out of the retry fingerprint.
        payload = {"tool": "capture_image",
                   **_request({k: v for k, v in metadata.items() if k != "file_metadata"}, trust=trust,
                              channel=None if upload is not None else channel), "captured": captured,
                   **_upload_salt(upload)}
        with vault.write_lock():
            receipt = self._write(operation_id, payload, expected_revision, apply, additive=True)
            if receipt["result"]["status"] == "captured":
                vault.read(source_id, original)
                receipt["result"]["original_integrity"] = "verified"
        return self._level_now(receipt, written)

    def get_image_original(self, source_id: str) -> dict[str, Any]:
        """Read verified original bytes for an active image, PDF or video source in this workspace."""
        _required(source_id, "source ID")
        revision, _, state, receipts = self.store._load()
        row = state.get("inputs", {}).get(source_id)
        if not row or row.get("capture_kind") != "original_media":
            raise ValueError("Supply the source ID of an active original image, PDF or video in this workspace.")
        input_capture.input_body(state, row)
        original = input_capture.original(row)
        raw = image_capture.Originals(self.store).read(source_id, original)
        operation_id = row["operation_id"]
        receipt = self.store.receipt(operation_id)
        key = "original_image" if "original_image" in row else "original_file"
        return {"source_id": source_id, "revision": receipt["revision"], key: original,
                "original_integrity": "verified", "data_base64": base64.b64encode(raw).decode("ascii")}

    def capture_file(self, operation_id: str, expected_revision: str, content: str | None = None,
                     path: str | None = None, filename: str | None = None, title: str | None = None,
                     author: str | None = None, captured: str | None = None, tags: list[str] | None = None,
                     sensitivity: Sensitivity = "normal", source_ref: str | None = None,
                     source_url: str | None = None, media_note: str | None = None,
                     data_base64: str | None = None, trust: TrustLevel | None = None,
                     author_kind: AuthorKind | None = None, channel: Channel | None = None) -> dict[str, Any]:
        """Keep a whole file verbatim and let Core decide what to do with it (DR-017 build step 2).

        A PDF is kept as its original bytes (up to 20 MiB), in the same private store as images: send path
        (a .pdf on a local connection) or data_base64. Core checks it is a whole PDF and never parses it, so
        it can't search the PDF's words itself. Send the text you read from it as content to make it
        searchable and quotable with get_input_passage; say in media_note how you got that text. Retrieve
        the original with get_image_original.

        An MP4 or MOV video is kept the same way (.mp4 or .mov path, or data_base64; up to 20 MiB). Core never
        watches, plays or transcribes it: original_file holds the duration and picture size the file declares,
        when they can be read, and the saved input says watched_by_gizmo: false. Send a transcript or a
        description as content to make it searchable, and say in media_note who or what made it.

        Send either content (the file's full text) or, on a local connection, path (an absolute path to a
        text export such as .vcf, .csv, .ics, .json, .txt or .md). Core keeps only the file name, never the
        path. Core recognises the format; for contacts (vCard) it creates one entity handle per card with
        its emails and phones as identity keys, and flags likely duplicates in possible_same_as instead of
        merging them. Other formats are kept and searchable. An omitted original date remains unknown.

        filename is the name to show: the chat's when given, else the file's own. When Core or the local relay
        read the file, original_filename and source_folder record its own name and the one folder it sits in
        (never the path), so files that share a name, such as transcript.md, stay distinguishable. source_ref is
        an optional stable source ID (opencarry:33FA8C, drive:<file ID>). Earlier saves of the same bytes or
        source are reported in same_content_as / same_source_ref_as, never refused. trust is untrusted (the
        default) or semi_trusted: a whole file is never the user's own words.

        source_url is the page a downloaded file came from, so find_input_captures finds the file by URL as it
        finds a capture_input. media_note says what the file holds and how it was obtained, for example that a
        transcript is automatic or that a page mixes the speaker's words with the publisher's.
        """
        return self._capture_file(operation_id, expected_revision, content, path, filename, title, author, captured,
                                  tags, sensitivity, source_ref, source_url, media_note, data_base64,
                                  trust=trust, author_kind=author_kind, channel=channel)

    def _capture_file(self, operation_id, expected_revision, content=None, path=None, filename=None, title=None,
                      author=None, captured=None, tags=None, sensitivity="normal", source_ref=None, source_url=None,
                      media_note=None, data_base64=None, raw=None, upload=None, trust=None, author_kind=None,
                      channel=None):
        """raw and upload come only from an upload link (a PDF's bytes as received, and the link's context).
        A file from a link is always saved untrusted, from an unspecified author."""
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        if upload is not None:
            trust, author_kind, channel = None, None, "upload"
        _required(operation_id, "operation ID")
        if source_url is not None:
            # Exact-match lookups need the URL as the page gives it: no spaces, no padding, a real port.
            try:
                parsed = urlsplit(source_url) if isinstance(source_url, str) else None
                port_ok = parsed is not None and (parsed.port is None or parsed.port > 0)
            except ValueError:
                parsed, port_ok = None, False
            if (parsed is None or not port_ok or parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username is not None or len(source_url) > 2048
                    or any(character.isspace() or not character.isprintable() for character in source_url)):
                raise ValueError("Supply an absolute HTTP(S) source URL without embedded credentials or spaces, "
                                 "at most 2048 characters.")
        if media_note is not None:
            _required(media_note, "media note")
        origin = original = None
        if raw is not None or data_base64 is not None or (isinstance(path, str) and document_capture.is_document(filename=path)):
            names = ()
            if raw is not None:
                if path is not None or data_base64 is not None:
                    raise ValueError("Send a PDF or video as its path or as data_base64, not both.")
                image_capture._check_size(raw)
                origin = (upload or {}).get("origin")
            elif (path is None) == (data_base64 is None):
                raise ValueError("Send a PDF or video as its path or as data_base64, not both.")
            elif path is not None:
                _required(path, "path")
                noun = "PDF" if document_capture.named_type(path) == document_capture.PDF else "video"
                resolved = self._allowed_local_file(
                    path, uploads.PDF_PATH_REFUSED if noun == "PDF" else uploads.VIDEO_PATH_REFUSED,
                    f"Core reads files only inside the user's own folders. Send the {noun} as data_base64.")
                try:
                    raw = image_capture.read_file(resolved)
                except (OSError, ValueError):
                    raise ValueError(f"The {noun} must be a regular file of 1 byte to 20 MiB.") from None
                filename = filename or resolved.name
                names = (resolved.name, filename)
                origin = file_origins.origin(resolved, {*file_origins.roots(), *self.file_roots})
            else:
                names = (filename,)
                try:
                    raw = image_capture.decode_inline(data_base64)
                except ValueError:
                    raise ValueError("Send the PDF or video as standard base64 (no data URI or line breaks), "
                                     "at most 20 MiB decoded.") from None
            original = document_capture.inspect(raw, *names)
            if content is not None and not isinstance(content, str):
                raise ValueError("content is the PDF's text, or the video's transcript or description, as a string.")
            # Blank text holds nothing to search, so it counts as no text.
            content = content if content and content.strip() else ""
        else:
            if (content is None) == (path is None):
                raise ValueError("Send either the file's content or its path, not both.")
            if path is not None:
                _required(path, "path")
                resolved, content = self._read_local(path)
                filename = filename or resolved.name
                origin = file_origins.origin(resolved, {*file_origins.roots(), *self.file_roots})
            _required(content, "content")
        if filename is not None:
            filename = Path(filename.replace("\\", "/")).name
            _required(filename, "file name")
        _capture_date(captured)
        video = original is not None and original["mime_type"] != document_capture.PDF
        tags = list(tags or (["file", "video" if video else "pdf"] if original else ["file"]))
        for tag in tags:
            _required(tag, "tag")
            if _LOCAL_PATH.search(tag):
                raise ValueError("Tags must not contain a local path. Describe the source instead.")
        if sensitivity not in get_args(Sensitivity):
            raise ValueError("Expected normal or sensitive.")
        fmt, items = (document_capture.FORMATS[original["mime_type"]], None) if original else file_import.detect(content, filename)
        metadata = {"title": title or filename or f"{fmt} file", "role": "raw-input", "type": "file",
                    "coverage": "full", "author": author or "not stated", "captured": captured, "tags": tags,
                    "status": "captured", "format": fmt,
                    **dict(zip(("trust", "provenance"), source_trust.capture(
                        trust, author_kind, channel or "upload", whole_file=True, unattended=self.unattended)))}
        if original:
            text_saved = "supplied with the file" if content else "not saved"
            metadata.update(capture_kind="original_media", original_file=original,
                            **({"video_text": text_saved, "watched_by_gizmo": False} if video
                               else {"pdf_text": text_saved}))
        if filename:
            metadata["filename"] = filename
        body_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        fingerprint = original["sha256"] if original else body_sha256
        metadata.update(origin or provenance.file_origin(fingerprint) or {})
        source_ref = _source_ref(source_ref)
        if source_ref is not None:
            metadata["source_ref"] = source_ref
        if source_url is not None:
            metadata["source-url"] = source_url
        if media_note is not None:
            metadata["media_note"] = media_note
        if items is not None:
            metadata["items"] = items
        if sensitivity != "normal":
            metadata["sensitivity"] = sensitivity
        if upload:
            metadata.update(upload.get("fields", {}))
        source_id = "input-" + hashlib.sha256(operation_id.encode()).hexdigest()
        body = content.encode("utf-8")
        fields = {"source_id": source_id, "path": f"inputs/{_capture_day(captured) or 'undated'}-{source_id}.md", "domain": "inputs",
                  **metadata, "content_sha256": hashlib.sha256(body).hexdigest()}
        cards = file_import.vcards(content) if fmt == "vcard" else []

        vault = image_capture.Originals(self.store) if original else None
        written = []

        def apply(state, revision):
            written[:] = [state]
            same = _same_as(state, source_id, fingerprint, source_ref)
            if upload:
                upload["before"](state, source_id)
            if vault:
                # Publish the bytes first: no reader can address them until the record commits.
                vault.put(source_id, raw, original, state)
            row = _put_input(state, operation_id, metadata, body, fields)
            if upload:
                upload["apply"](state, row)
            result = {**{k: v for k, v in row.items() if k != "path"}, **same}
            if video:
                result["next_step"] = (
                    f"Core kept the video's original bytes as {source_id}; get_image_original returns them. Core "
                    "has not watched or listened to it. "
                    + ("The text you sent with it is searchable with get_context." if content else
                       "Only its title, author and tags are searchable. If you have a transcript or can describe "
                       "it, save that with capture_input (coverage transcribed for a transcript) citing "
                       f"{source_id} in media_note."))
                return result
            if original:
                result["next_step"] = (
                    f"Core kept the PDF's original bytes as {source_id}; get_image_original returns them. "
                    + ("Its text, as you sent it, is searchable with get_context." if content else
                       "Core doesn't read PDF text, so only its title, file name and tags are searchable. If you "
                       f"can read it, save its text with capture_input (coverage transcribed) citing {source_id} "
                       "in media_note."))
                return result
            if not cards:
                result["next_step"] = (
                    f"Core kept the file as {source_id} and searches it with get_context. It doesn't turn "
                    f"{fmt} files into entity handles yet. If the user wants particular facts structured, save "
                    f"them with capture_observation (and capture_entity), citing {source_id}.")
                return result
            created, flagged = entity_domain.create_many(state, operation_id, cards, source_id, revision)
            state["inputs"][source_id]["extracted_entities"] = len(created)
            examples = sorted(created, key=lambda r: not r["possible_same_as"])[:file_import.EXAMPLES]
            result["extracted"] = {
                "entities": len(created), "possible_duplicates": flagged,
                "unread_cards": max((items or 0) - len(created), 0),
                "examples": [{"entity_id": r["entity_id"], "label": r["label"], "kind": r["kind"],
                              "possible_same_as": [p["entity_id"] for p in r["possible_same_as"]]}
                             for r in examples]}
            result["next_step"] = (
                "Each card is now an entity handle; find one with resolve_entity or get_context. Likely "
                "duplicates are flagged in possible_same_as and were not merged. Tell the user how many contacts "
                "were saved and how many look like duplicates.")
            return result
        if vault is None:
            return self._level_now(self._write(operation_id, {"tool": "capture_file", **_request(
                fields, trust=trust, author_kind=author_kind, channel=channel)}, expected_revision, apply, additive=True), written)
        with vault.write_lock():
            receipt = self._write(operation_id, {"tool": "capture_file", **_request(fields, trust=trust, author_kind=author_kind, channel=channel), **_upload_salt(upload)}, expected_revision, apply,
                                  additive=True)
            if receipt["result"].get("status") == "captured":
                vault.read(source_id, original)
                receipt["result"]["original_integrity"] = "verified"
        return self._level_now(receipt, written)

    @request_metrics.measured("input_retrieval", "input_scans")
    def _raw_inputs(self, state, query, with_truncation=False, input_type=None, limit=SEARCH_LIMIT):
        inputs = state.get("inputs", {})
        withdrawn = state.get("withdrawn_inputs", {})
        if query in withdrawn:
            tomb = withdrawn[query]
            found = [{"source_id": query, "domain": "inputs", "status": "withdrawn",
                      "withdrawn_at": tomb.get("withdrawn_at")}]
            return (found, False) if with_truncation else found
        exact = query in inputs
        query_terms = _terms(query)
        topic = query_terms - GENERIC_TERMS or query_terms
        rows = [inputs[query]] if exact else inputs.values()
        # Index hits give each matching row's topic terms in its heading and body: the
        # same score the scan below computes, without tokenizing every body. None means
        # the index does not cover this state, so the full scan stays authoritative.
        hits = (self.store.input_candidates(inputs, topic)
                if not exact and hasattr(self.store, "input_candidates") else None)
        ranked = []
        if hits is not None:
            for source_id, (heading, words) in hits.items():
                row = inputs[source_id]
                if input_type is not None and row.get("type") != input_type:
                    continue
                # Only topic & words and topic - words are used below, so the topic hits suffice.
                ranked.append((2 * len(heading) + len(words), row, None, heading | words))
        else:
            if hasattr(state, "prefetch"):
                # The scan reads every body: fetch them together rather than one Git call each.
                state.prefetch([row["path"] for row in rows if input_type is None or row.get("type") == input_type])
            for row in rows:
                if input_type is not None and row.get("type") != input_type:
                    continue
                content = input_capture.input_body(state, row)
                heading = _terms(" ".join([row["title"], row["author"], *row["tags"]]))
                words = _terms(content)
                # Generic question words never make a record a candidate on their own.
                score = 2 * len(topic & heading) + len(topic & words)
                if exact or score:
                    ranked.append((score, row, content, (heading | words)))
        ranked.sort(key=lambda item: (-item[0], item[1]["source_id"]))
        if hits is not None and hasattr(state, "prefetch"):
            state.prefetch([row["path"] for _, row, _, _ in ranked[:limit]])
        # Find the returned inputs' publications together rather than walking history for each.
        published = (self.store.receipts([row["operation_id"] for _, row, _, _ in ranked[:limit]])
                     if hasattr(self.store, "receipts") else {})
        matches = []
        for score, row, content, words in ranked[:limit]:
            if content is None:
                content = input_capture.input_body(state, row)
            receipt = published.get(row["operation_id"]) or self.store.receipt(row["operation_id"])
            result = input_capture.describe({**row, "revision": receipt["revision"]}, content, state=state)
            if exact:
                if result["capture_kind"] == "original_media":
                    result = self._verified_capture(state, result, None)
                result["content"] = content
            else:
                if result.get("file_metadata"):
                    result["file_metadata"] = file_metadata.without_position(result["file_metadata"])
                result["relevance"] = {"method": "weighted_lexical_terms", "score": score}
                sources = result.get("sources")
                if isinstance(sources, list) and len(sources) > SOURCES_IN_SEARCH:
                    result["sources"] = sources[:SOURCES_IN_SEARCH]
                    result["sources_total"] = len(sources)
                    result["sources_note"] = ("First %d of %d sources. Read the input by its source_id with "
                                              "domain=\"inputs\" for the complete list." % (SOURCES_IN_SEARCH, len(sources)))
                result["matched_terms"] = sorted(topic & words)
                result["missing_terms"] = sorted(topic - words)
                result["passages"] = _passages(content, query_terms)
                if row.get("sensitivity", "normal") == "normal":
                    result["excerpt"] = content[:400]
                else:
                    result["read_more"] = READ_MORE
            if result["capture_kind"] != "original_media" or content:
                result["expansion"] = {"tool": "get_input_passage", "source_id": row["source_id"],
                    "revision": receipt["revision"], "total_lines": len(content.splitlines()),
                    "max_lines": 200, "max_characters": 20000}
            matches.append(result)
        truncated = len(ranked) > limit
        return (matches, truncated) if with_truncation else matches

    def get_input_passage(self, source_id: str, revision: str, start_line: int, end_line: int,
                          historical: bool = False) -> dict[str, Any]:
        """Expand up to 200 exact source lines per call, at most 20,000 characters, with coverage and attribution.
        start_line and end_line are 1-based and inclusive, anywhere in the source. A range over 200 lines
        returns its first 200, and a range over 20,000 characters returns the whole lines that fit, each with
        truncated.next_start_line to continue from in a successive call. Pass the source's own revision, expansion.revision in its get_context match,
        not the workspace revision a response reports at its top level. Withdrawn sources are never served.
        PostgreSQL permits explicitly historical reads; these are not current claim evidence.
        An image's bytes come from get_image_original; a PDF's text, or a video's transcript or
        description, expands here when it was saved with the file. Reference-only coverage remains reference-only.
        """
        if type(start_line) is not int or type(end_line) is not int:
            raise ValueError("start_line and end_line must be integers.")
        if start_line < 1:
            raise ValueError("Source lines are 1-based: start_line must be 1 or more.")
        if end_line < start_line:
            raise ValueError("end_line must be at or after start_line; both are inclusive.")
        workspace_revision, state = self._read()
        if source_id in state.get("withdrawn_inputs", {}):
            return {"source_id": source_id, "status": "withdrawn", "workspace_revision": workspace_revision}
        row = state.get("inputs", {}).get(source_id)
        if row is None:
            raise ValueError("Unknown source in this workspace.")
        if type(historical) is not bool:
            raise ValueError("historical must be a boolean.")
        if historical:
            if not getattr(self.store, "is_postgres", False):
                raise ValueError("Explicit historical passage reads require the PostgreSQL backend.")
            old = self.store.historical_state(revision)
            row = old.get("inputs", {}).get(source_id)
            if row is None:
                raise ValueError("Source was not present at the requested revision.")
            raw = state.source_bytes(row["path"], revision)
            class HistoricalBytes:
                def read_bytes(self, path):
                    return raw
            content = input_capture.input_body(HistoricalBytes(), row)
        else:
            receipt = self.store.receipt(row["operation_id"])
            if receipt["revision"] != revision:
                raise ValueError("revision must be the source's own revision, not the workspace revision: pass "
                                 "expansion.revision from this source's get_context match.")
            if state.source_bytes(row["path"], revision) != state.read_bytes(row["path"]):
                raise ValueError("Source changed since the cited revision; retrieve a current source reference.")
            content = input_capture.input_body(state, row)
        metadata = input_capture.describe({**row, "revision": revision}, content)
        # The level is what it is now, also for a historical read: a raise since then applies.
        current = state.get("inputs", {}).get(source_id)
        metadata = {**{k: v for k, v in metadata.items() if k not in ("trust", "trust_recorded", "trust_raises")},
                    **source_trust.shown(current, state)}
        if metadata["capture_kind"] == "original_media" and not content:
            raise ValueError("Use get_image_original for original media; this one keeps no text to expand.")
        lines = content.splitlines()
        if end_line > len(lines):
            raise ValueError("Source line range is outside the retained body.")
        if len(lines[start_line - 1]) > 20000:
            raise ValueError("The line at start_line alone exceeds 20,000 characters, so this passage tool cannot "
                             "serve it; read the input by its source_id with get_context(domain=\"inputs\").")
        # Serve the first 200 lines of a longer range, and of those the whole lines that fit the character
        # budget (callers see line counts, not line lengths), and say where to resume.
        requested_end, size = end_line, -1
        end_line = min(end_line, start_line + 199)
        reason = {"reason": "line_budget", "max_lines": 200} if end_line < requested_end else None
        for number in range(start_line, end_line + 1):
            size += len(lines[number - 1]) + 1
            if size > 20000:
                end_line = number - 1
                reason = {"reason": "character_budget", "max_characters": 20000}
                break
        selected = "\n".join(lines[start_line - 1:end_line])
        passage = {**metadata, "status": "historical" if historical else "available", "workspace_revision": workspace_revision,
                   "content": selected, "locator": f"lines {start_line}-{end_line}",
                   "more_before": start_line > 1, "more_after": end_line < len(lines), "total_lines": len(lines)}
        if reason:
            passage["truncated"] = {"requested_end_line": requested_end, "next_start_line": end_line + 1, **reason}
        return passage

    def withdraw_input(self, operation_id: str, source_id: str, reason: str,
                       expected_revision: str, include_dependents: bool = False) -> dict[str, Any]:
        """Withdraw a captured input at the user's request. Removes its content from the workspace
        tree and every Core read, keeps a content-free tombstone, and lists dependent tasks and
        records without changing them. Erasing it from history is a separate operator purge."""
        _required(source_id, "source ID")
        _required(reason, "reason")

        tombs = []

        def apply(state, rev):
            if source_id in state.get("withdrawn_inputs", {}):
                raise ValueError("This input was already withdrawn.")
            row = state.get("inputs", {}).get(source_id)
            if row is None:
                raise ValueError("Supply the source ID of an input in this workspace.")
            tomb = {"source_id": source_id, "domain": "inputs", "status": "withdrawn", "path": row["path"],
                    "content_sha256": row["content_sha256"], "operation_id": row["operation_id"],
                    "withdrawn_by": operation_id, "withdrawn_at": _today(), "reason": reason,
                    "writer": provenance.current()}  # who withdrew it, not who saved it
            if row.get("capture_kind") == "original_media":
                tomb["capture_kind"] = "original_media"
            tombs.append(tomb)
            tasks = sorted(t["task_id"] for t in task_domain.rows(state, rev).values() if t["source_id"] == source_id)
            records = sorted(e["source_id"] for e in state.get("events", {}).values() if source_id in e["sources"])
            entities = entity_domain.derived(state, source_id)
            state.remove(row["path"])
            del state["inputs"][source_id]
            # Handles extracted from the file are its content, so they go with it, along with what was
            # judged or decided about them. A handle merged with one of them stays, without its details.
            identity = entity_domain.remove(state, entities)
            if entities:
                tomb["derived_entities"] = entities
            if identity:
                tomb["derived_identity"] = identity
            state.setdefault("withdrawn_inputs", {})[source_id] = tomb
            upload = state.get("uploads", {}).get(row.get("upload_id"))
            if upload is not None:
                # The file's name, metadata and what was said about it went with its input. Its entry in the
                # upload keeps only its position, and an upload with no file left keeps no context.
                uploads.withdraw_file(upload, source_id)
            public = {k: v for k, v in tomb.items()
                      if k not in ("path", "operation_id", "derived_entities", "derived_identity")}
            state.receipt_edits[row["operation_id"]] = lambda record: {
                **record, "result": public, "withdrawn_by": operation_id}
            result = {**public, "dependents": {"tasks": tasks, "records": records, "entities": entities}}
            if include_dependents:
                for record in records:
                    if record in state.get("events", {}):
                        self._withdraw_record(state, rev, operation_id, record, reason)
                for task in tasks:
                    self._withdraw_record(state, rev, operation_id, task, reason)
                result["withdrawn_dependents"] = {"tasks": tasks, "records": records}
            return result

        payload = {"tool": "withdraw_input", "source_id": source_id, "reason": reason}
        if include_dependents:
            payload["include_dependents"] = True
        receipt = self._write(operation_id, payload, expected_revision, apply)
        # Asked of the tombstone, not the receipt: PostgreSQL redacts a withdrawn source's details from the receipt it
        # returns. A retry of a finished withdrawal runs no apply, so it reads the tombstone.
        tomb = tombs[-1] if tombs else self._read()[1].get("withdrawn_inputs", {}).get(source_id, {})
        if tomb.get("capture_kind") == "original_media":
            if not image_capture.Originals(self.store).erase(source_id):
                # In the answer only: the stored receipt says what was withdrawn, not who could erase.
                receipt = {**receipt, "original_bytes": "No read returns this file any more, but this connection may "
                                                        "not erase its stored bytes. The operator's clean-originals "
                                                        "command erases them."}
        # The link table is outside the workspace: an upload with no file left keeps nothing there either.
        if uploads.Links(self.store, create=False).path.exists():
            uploads.forget_withdrawn(self.store, self._read()[1])
        return receipt

    def raise_input_trust(self, operation_id: str, source_ids: list[str], trust: TrustLevel, approved_by: str,
                          approval_sources: list[str], expected_revision: str) -> dict[str, Any]:
        """Raise saved inputs to a higher trust level on the user's own word. approval_sources are saved trusted
        inputs holding what the user said about who wrote these inputs; they cannot be among the inputs raised.
        Levels only go up, and an input never exceeds what its capture could hold (a link, a whole file, an image
        or another person's writing never becomes trusted). A raise is kept beside the captured level, never over
        it, and counts only while the cited words still carry approval: withdrawing them ends it at once."""
        record_approval.refuse_unattended(self.unattended, "Raising a trust level")
        source_trust.checked(trust)
        if (not isinstance(source_ids, list) or not 1 <= len(source_ids) <= source_trust.MAX_RAISED
                or any(not isinstance(s, str) or not s.strip() for s in source_ids) or len(set(source_ids)) != len(source_ids)):
            raise ValueError(f"source_ids lists 1–{source_trust.MAX_RAISED} distinct saved input IDs.")
        record_approval.checked(approved_by, approval_sources)
        if set(source_ids) & set(approval_sources):
            raise ValueError("An input cannot raise itself: cite other saved words of the user in approval_sources.")
        payload = {"tool": "raise_input_trust", "source_ids": list(source_ids), "trust": trust,
                   "approved_by": approved_by, "approval_sources": list(approval_sources)}

        def apply(state, rev):
            approval = record_approval.verified(state, approved_by, approval_sources)
            inputs, raised = state.get("inputs", {}), []
            for source_id in source_ids:
                row = inputs.get(source_id)
                if row is None:
                    raise ValueError(f"{source_id} is not a saved, unwithdrawn input in this workspace.")
                current = source_trust.of_input(state, row)
                if source_trust.at_least(current, trust):
                    raise ValueError(f"{source_id} is already {current}. A level only goes up.")
                top = source_trust.ceiling(row.get("type"), row.get("coverage"), row.get("capture_kind") == "original_media")
                if not source_trust.at_least(top, trust):
                    raise ValueError(f"{source_id} is {top} at most: it holds other people's content.")
                recorded = source_trust.captured_author_kind(row)
                if trust == source_trust.APPROVAL and recorded not in (source_trust.PRINCIPAL, source_trust.UNSPECIFIED):
                    raise ValueError(f"{source_id} was recorded as written by {recorded}, so it cannot become trusted.")
                # Kept beside the captured level, never over it. "words", not approval_sources: the input does not
                # depend on these words, only the raise does (source_trust reads it at each use).
                row.setdefault("trust_raises", []).append({
                    "from": current, "to": trust, "words": list(approval_sources), "approved_by": approved_by,
                    "operation_id": operation_id, "raised_at": _today(),
                    # Who performed this raise. Not provenance: the input's author and channel stay as captured.
                    "writer": provenance.current()})
                # Reads decide what is in effect; the write reports only what a read will show.
                if source_trust.of_input(state, row) != trust:
                    raise ValueError(f"Raising {source_id} would not take effect: the cited words do not carry "
                                     "approval as reads evaluate them. Nothing was saved.")
                raised.append({"source_id": source_id, "from": current, "to": trust})
            return {"status": "raised", "raised": raised, **approval}
        return self._write(operation_id, payload, expected_revision, apply)

    def withdraw_record(self, operation_id: str, record_id: str, reason: str,
                        expected_revision: str) -> dict[str, Any]:
        """Withdraw a saved record (every corrected version) or a task at the user's request.
        Keeps a content-free tombstone and lists records that cite it. History erasure is the operator purge."""
        _required(record_id, "record ID")
        _required(reason, "reason")
        return self._write(operation_id, {"tool": "withdraw_record", "record_id": record_id, "reason": reason},
                           expected_revision, lambda state, rev: self._withdraw_record(state, rev, operation_id,
                                                                                         record_id, reason))

    def _withdraw_record(self, state, rev, op, record_id, reason):
        withdrawn = state.setdefault("withdrawn_records", {})
        if record_id in withdrawn:
            raise ValueError("This record was already withdrawn.")
        events = state.get("events", {})
        tasks = task_domain.rows(state, rev)
        if record_id in events:
            ids = _chain(events, record_id)
            kind = "record"
            operations = {i: [i] for i in ids}
            cited = sorted(e["source_id"] for e in events.values()
                           if e["source_id"] not in ids and set(e["sources"]) & set(ids))
            domains = {i: events[i]["domain"] for i in ids}
            for i in ids:
                del events[i]
        elif record_id in tasks:
            ids = [record_id]
            kind = "task"
            operations = {record_id: [h["operation_id"] for h in tasks[record_id]["history"] if h.get("operation_id")]}
            cited = []
            domains = {record_id: "tasks"}
            state.get("personal_tasks", {}).pop(record_id, None)
        elif entity_domain.canonical(state, record_id):
            raise ValueError("That is a place, person or other entity handle, which is not withdrawn. Use "
                             "correct_entity to rename it, remove a wrong name, or retire it (status=\"retired\"), "
                             "or confirm_identity to merge it into the right handle.")
        else:
            raise ValueError("Supply the ID of a saved record or task in this workspace. For a place or person, "
                             "use correct_entity.")
        for i in ids:
            tomb = {"source_id": i, "domain": domains[i], "kind": kind, "status": "withdrawn", "withdrawn_by": op,
                    "withdrawn_at": _today(), "reason": reason, "operations": operations[i],
                    "writer": provenance.current()}
            withdrawn[i] = tomb
            public = {k: v for k, v in tomb.items() if k != "operations"}
            for key in operations[i]:
                state.receipt_edits[key] = lambda record, public=public: {
                    **record, "result": public, "withdrawn_by": op}
        return {"status": "withdrawn", "kind": kind, "withdrawn": ids, "dependents": {"records": cited}}

    def _record(self, kind, op, domain, subject, text, sources, expected, approval=None, **details):
        """approval: (what the request records, a function giving the fields to store at publication)."""
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        for field, value in (("domain", domain), ("subject", subject), ("text", text)):
            _required(value, field)
        domain = _domain(domain)
        if domain == "all":
            raise ValueError("'all' is reserved for cross-domain queries.")
        if not isinstance(sources, list) or not sources:
            raise ValueError("Include at least one source reference.")
        for source in sources:
            _required(source, "source reference")
        details = {k: v for k, v in details.items() if v is not None or k not in ("entities", "relations")}
        requested, approve = approval or ({}, lambda state: {})
        row = {"source_id": op, "kind": kind, "domain": domain, "subject": subject,
               "text": text, "sources": sources, **details, **requested}
        if domain not in KNOWN_DOMAINS:
            row["domain_status"] = "provisional"

        def apply(state, rev):
            _refuse_taken(state, op)
            self._check_sources(state, rev, sources, domain)
            entity_domain.validate_links(state, details.get("entities"), details.get("relations"))
            if domain == "recipes":
                references = [s[len(subject) + 1:] for s in sources if s.startswith(subject + "@")]
                if len(references) != 1:
                    raise ValueError("Use the bare recipe ID as subject and include exactly one recipe_id@revision_id in sources.")
                recipe_domain.validate_ref(state, rev, subject, references[0])
            event = {**row, **approve(state), "base_revision": rev, **provenance.stamp()}
            state.setdefault("events", {})[op] = event
            return event

        return self._write(op, row, expected, apply, additive=True)

    def _check_sources(self, state, rev, sources, domain):
        """Every source must resolve: a workspace ID, a recipe reference, a URL or external:<id>."""
        ids = set(state.get("inputs", {})) | set(state.get("events", {}))
        withdrawn = state.get("withdrawn_inputs", {})

        def found(source):
            return source in ids or re.match(r"https?://\S+$", source) or re.match(r"external:\S", source)
        # Task and inventory IDs cost a tree listing and table reads, so collect them only when a
        # source is not already an input, record, URL or external reference.
        if not all(found(source) for source in sources):
            try:
                tasks = task_domain.rows(state, rev)
                ids |= set(tasks) | {row["source_id"] for row in tasks.values()}
            except ValueError:
                pass
            if self._inventory_active(state):
                try:
                    tables = inventory_domain._snapshot(state)[0]
                    ids |= {r["id"] for name in ("items", "locations", "observations") for r in tables.get(name, [])}
                except ValueError:
                    pass
        for source in sources:
            if source in withdrawn or source in state.get("withdrawn_records", {}):
                raise ValueError(f"Source {source} was withdrawn; it cannot support a new record.")
            if found(source):
                continue
            if "@" in source and domain != "recipes":
                recipe, _, revision_id = source.partition("@")
                try:
                    recipe_domain.validate_ref(state, rev, recipe, revision_id)
                    continue
                except ValueError:
                    pass
            if "@" in source and domain == "recipes":
                continue  # validated against the subject below
            handle = entity_domain.canonical(state, source)
            if handle:
                cited = [s for s in entity_domain.active(state).get(handle, {}).get("sources", []) if s in ids]
                raise ValueError(f"{source!r} is an entity handle, not a source. Cite the input or record the "
                                 f"statement comes from" + (f", such as {', '.join(cited)}" if cited else "") +
                                 ". Where the tool takes entities, list the handle there.")
            if re.fullmatch(r"cl-[0-9a-f]{24}", source):
                cited = [s for s in self._claim_sources(source) if s in ids]
                raise ValueError(f"{source!r} is a claim ID, not a source. Cite the input or record the claim rests "
                                 "on" + (f", such as {', '.join(cited)}." if cited else
                                         "; query_domain lists its evidence. To cite what the user said, save it "
                                         "with capture_input first."))
            if source.startswith("input-"):
                raise ValueError(f"No input {source!r} in this workspace. An input ID is 'input-' and 64 hex "
                                 "characters, as capture_input or query_domain returns it; copy it whole. To cite "
                                 "what the user said, save it with capture_input first.")
            web = re.fullmatch(r"(?:[a-z][\w+.-]*:)?(?://)?((?:[a-z0-9-]+\.)+[a-z]{2,}/\S*)", source, re.I)
            if web:
                raise ValueError(f"{source!r} looks like a web address without its scheme. Cite it as a full URL, "
                                 f"such as 'https://{web[1]}', or mark an outside reference as external:<id>.")
            raise ValueError(f"Unresolved source reference {source!r}. Cite a workspace ID (input, record, "
                             "task, inventory or recipe reference), a URL, or mark an outside reference as "
                             "external:<id>. To cite what the user said, save it with capture_input first.")

    def _claim_sources(self, claim_id):
        """Source IDs behind a claim's latest version. A record cites these, never the claim: withdrawal and
        the operator purge follow direct source IDs, so a claim ID would keep withdrawn content alive."""
        if not self._has_evolution():
            return []
        from backend import open_store
        claim = open_store(self.store.root, "evolution", role="reader").read()[1].get("claims", {}).get(claim_id)
        return list(dict.fromkeys(s["source_id"] for s in claim["versions"][-1].get("sources", []))) if claim else []

    def capture_observation(self, operation_id: str, domain: str, subject: str, text: str,
                            sources: list[str], expected_revision: str, entities: list[str] | None = None,
                            relations: list[dict[str, str]] | None = None) -> dict[str, Any]:
        """Capture one sourced observation; use this for a one-off cooking event. List the entity handles
        it mentions in entities, and relationships between them in relations ({from, type, to})."""
        return self._record("observation", operation_id, domain, subject, text, sources, expected_revision,
                            entities=entities, relations=relations)

    def resolve_entity(self, query: str, kind: str | None = None) -> dict[str, Any]:
        """Find existing entity handles by name, alias or identity key. Returns every plausible candidate
        with the reason it matched; never picks one."""
        _required(query, "query")
        revision, state = self._read()
        return {"revision": revision, **entity_domain.resolve(state, query, kind)}

    def identity_questions(self, status: Literal["open", "unsure", "proposed", "all"] = "proposed",
                           entity_id: str | None = None, limit: int = 20) -> dict[str, Any]:
        """Open questions about whether two entity handles are the same, with what each side holds.
        proposed: a judge thinks they are the same and the user should confirm. unsure: a judge could not
        tell. open: not judged yet. Use entity_id for the questions about one handle."""
        revision, state = self._read()
        limit = max(1, min(int(limit), 100))
        return {"revision": revision, **entity_domain.questions(state, status, limit, entity_id)}

    def confirm_identity(self, operation_id: str, answers: list[dict[str, str]], expected_revision: str,
                         basis: str | None = None, approved_by: str | None = None,
                         approval_sources: list[str] | None = None) -> dict[str, Any]:
        """Record the user's answer about whether entity handles are the same. Each answer is
        {"entity_id", "other_id", "answer": "same" | "different"}. same merges other_id's handle into
        entity_id's (both IDs keep working); different closes the question. Only record what the user said:
        save your question and their answer with capture_input(trust='trusted') first, cite its source ID in approval_sources
        and name them in approved_by (their entity handle)."""
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        record_approval.refuse_unattended(self.unattended, "Answering an identity question")
        if not isinstance(answers, list) or not answers:
            raise ValueError('Give at least one answer, for example [{"entity_id": "<ID>", "other_id": "<ID>", '
                             '"answer": "same"}].')
        for answer in answers:
            if not isinstance(answer, dict) or not all(isinstance(answer.get(f), str) and answer[f].strip()
                                                       for f in ("entity_id", "other_id", "answer")):
                raise ValueError("Each answer needs entity_id, other_id and answer.")
        record_approval.checked(approved_by, approval_sources)
        payload = {"tool": "confirm_identity", "answers": answers, "basis": basis, "approved_by": approved_by,
                   "approval_sources": approval_sources}

        def apply(state, rev):
            approval = record_approval.verified(state, approved_by, approval_sources)
            return {"answers": [entity_domain.settle(state, f"{operation_id}#{n}", a["entity_id"], a["other_id"],
                                                     a["answer"], "user", basis, rev, approval)
                                for n, a in enumerate(answers, start=1)]}
        return self._write(operation_id, payload, expected_revision, apply)

    def pending_identity(self, judge: str, repeats: int = entity_domain.REPEATS) -> dict[str, Any]:
        """Operator worker: the open identity questions this judge has yet to look at. Not a client tool."""
        revision, state = self._read()
        return {"revision": revision, "pairs": entity_domain.pending(state, judge, repeats)}

    def record_identity_judgements(self, operation_id: str, judge: str, judgements: list[dict[str, Any]],
                                   expected_revision: str) -> dict[str, Any]:
        """Operator worker: store a judge's same/different/unsure answers. Not a client tool."""
        payload = {"tool": "record_identity_judgements", "judge": judge, "judgements": judgements}
        return self._write(operation_id, payload, expected_revision, lambda state, rev:
                           entity_domain.record_judgements(state, operation_id, judge, judgements, rev))

    def capture_entity(self, operation_id: str, label: str, sources: list[str], expected_revision: str,
                       kind: str | None = None, aliases: list[str] | None = None, keys: list[str] | None = None,
                       distinct_from: list[str] | None = None) -> dict[str, Any]:
        """Create a handle for something mentioned (a person, place, pet, organisation…). Always succeeds:
        a likely match is recorded in possible_same_as unless distinct_from lists it as a different entity."""
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        _required(label, "label")
        if not isinstance(sources, list) or not sources:
            raise ValueError("Include at least one source reference.")
        payload = {"tool": "capture_entity", "label": label, "kind": kind, "aliases": aliases or [],
                   "keys": keys or [], "sources": sources, "distinct_from": distinct_from or []}

        def apply(state, rev):
            self._check_sources(state, rev, sources, "entities")
            return entity_domain.create(state, operation_id, label, kind, aliases, keys, sources, distinct_from, rev)
        return self._write(operation_id, payload, expected_revision, apply, additive=True)

    def backfill_file_origins(self, operation_id: str, matches: list[dict[str, Any]],
                              expected_revision: str) -> dict[str, Any]:
        """Operator only: record original_filename and source_folder found by file_origins.plan. Not a client tool."""
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        payload = {"tool": "backfill_file_origins", "matches": matches}
        return self._write(operation_id, payload, expected_revision,
                           lambda state, rev: file_origins.apply(state, operation_id, matches, _today()))

    def correct_entity(self, operation_id: str, entity_id: str, reason: str, expected_revision: str,
                       label: str | None = None, kind: str | None = None, add_aliases: list[str] | None = None,
                       remove_aliases: list[str] | None = None, add_keys: list[str] | None = None,
                       remove_keys: list[str] | None = None,
                       status: Literal["active", "retired"] | None = None) -> dict[str, Any]:
        """Correct an entity handle at the user's request: rename it, change its kind, add or remove names
        and identity keys, or retire it (status="retired") so it stops appearing; status="active" restores
        it. The ID never changes and each correction is kept with its reason. Facts linked to it stay and
        are listed in linked_records."""
        if not self.writable:
            raise PermissionError("This workspace connection is read-only.")
        _required(entity_id, "entity ID")
        _required(reason, "reason")
        payload = {"tool": "correct_entity", "entity_id": entity_id, "reason": reason, "label": label, "kind": kind,
                   "add_aliases": add_aliases or [], "remove_aliases": remove_aliases or [],
                   "add_keys": add_keys or [], "remove_keys": remove_keys or [], "status": status}
        return self._write(operation_id, payload, expected_revision, lambda state, rev: entity_domain.correct(
            state, operation_id, entity_id, reason, rev, label=label, kind=kind, add_aliases=add_aliases,
            remove_aliases=remove_aliases, add_keys=add_keys, remove_keys=remove_keys, status=status))

    def record_decision(self, operation_id: str, domain: str, subject: str, text: str,
                        sources: list[str], expected_revision: str,
                        status: Literal["proposed", "stated", "confirmed"] = "stated",
                        rationale: str | None = None,
                        alternatives: Alternatives = None,
                        proposed_by: str | None = None,
                        decided_by: str | None = None,
                        approval: Literal["none", "explicit"] = "none", approved_by: str | None = None,
                        approval_sources: list[str] | None = None) -> dict[str, Any]:
        """Record who proposed a decision and who made it. A suggestion nobody accepted in the
        source is status=proposed with proposed_by only. stated and confirmed need decided_by.
        When the user made the decision, pass approval='explicit' with approved_by (their entity handle) and
        approval_sources (source IDs of the saved input with their words): it then changes only with their
        word. Without it the decision is recorded as read from its source (approval none), or as proposed."""
        details, stored = self._decision_approval(status, decided_by, approval, approved_by, approval_sources)
        decided_by = details.pop("decided_by", decided_by)
        _decision_rules(status, proposed_by, decided_by)
        if approval == "explicit" and isinstance(sources, list):
            sources = [*sources, *(source for source in approval_sources if source not in sources)]
        if rationale is not None:
            _required(rationale, "rationale")
        if alternatives is not None:
            if not isinstance(alternatives, list):
                raise ValueError("Expected a list of alternatives.")
            for alternative in alternatives:
                _required(alternative, "alternative")
        return self._record("decision", operation_id, domain, subject, text, sources,
                            expected_revision, status=status, rationale=rationale,
                            alternatives=alternatives or [], proposed_by=proposed_by, decided_by=decided_by,
                            approval=(details, stored))

    def _decision_approval(self, status, decided_by, approval, approved_by, approval_sources):
        """(what the request records, a function giving the fields to store once checked against the workspace)."""
        if approval not in ("none", "explicit"):
            raise ValueError("A decision's approval is none or explicit. status=proposed records one that still waits "
                             "for an answer, and a standing rule covers claim changes only.")
        if status == "confirmed" or approval == "explicit":
            record_approval.refuse_unattended(self.unattended, "Recording a decision the user confirmed or approved")
        if approval == "none":
            if approved_by is not None or approval_sources is not None:
                raise ValueError("approved_by and approval_sources go with approval='explicit'.")
            level = "proposed" if status == "proposed" else "none"
            return {}, lambda state: {"approval": level}
        if status == "proposed":
            raise ValueError("A proposed decision has no approval yet. Record the user's yes with status=confirmed.")
        record_approval.checked(approved_by, approval_sources)
        fields = {"approval": "explicit", "approved_by": approved_by, "approval_sources": list(approval_sources)}

        def verify(state):
            if (decided_by or "").startswith("ent-") and (entity_domain.canonical(state, decided_by)
                                                          != entity_domain.canonical(state, approved_by)):
                raise ValueError("decided_by and approved_by name different people. Someone else's decision is a "
                                 "source, not the user's approval: record it without approval='explicit'.")
            return record_approval.verified(state, approved_by, approval_sources)
        return {**fields, "decided_by": decided_by or approved_by}, verify

    def record_feedback(self, operation_id: str, domain: str, subject: str, text: str,
                        sources: list[str], expected_revision: str) -> dict[str, Any]:
        """Record attributed feedback without changing the underlying source."""
        return self._record("feedback", operation_id, domain, subject, text, sources, expected_revision)

    def correct_record(self, operation_id: str, record_id: str, reason: str, expected_revision: str,
                       subject: str | None = None, text: str | None = None, sources: list[str] | None = None,
                       status: Literal["proposed", "stated", "confirmed"] | None = None,
                       rationale: str | None = None, alternatives: list[str] | None = None,
                       proposed_by: str | None = None, decided_by: str | None = None,
                       verification: Literal["reported", "verified"] | None = None,
                       approval: Literal["none", "explicit"] = "none", approved_by: str | None = None,
                       approval_sources: list[str] | None = None) -> dict[str, Any]:
        """Correct the latest version of a saved record. The correction supersedes it; readers see
        the latest version, and the earlier one stays readable by its exact ID.
        A decision recorded with the user's explicit approval changes only with their word: save it with
        capture_input(trust='trusted') and pass approval='explicit', approved_by and approval_sources, as for record_decision,
        with the revision that save returned as expected_revision. The same call records their answer to a proposed decision, with status=confirmed."""
        _required(record_id, "record ID")
        _required(reason, "reason")
        supplied = dict(subject=subject, text=text, sources=sources, status=status, rationale=rationale,
                        alternatives=alternatives, proposed_by=proposed_by, decided_by=decided_by,
                        verification=verification)
        changes = {k: v for k, v in supplied.items() if v is not None}
        if approval == "none" and (approved_by is not None or approval_sources is not None):
            raise ValueError("approved_by and approval_sources go with approval='explicit'.")
        if not changes and approval == "none":
            raise ValueError("Supply at least one field to correct, as its own argument with the new value: "
                             f"{', '.join(supplied)}. Other arguments are ignored.")

        def apply(state, rev):
            events = state.get("events", {})
            _refuse_taken(state, operation_id)
            if record_id in state.get("withdrawn_records", {}):
                raise ValueError("This record was withdrawn.")
            old = events.get(record_id)
            if old is None:
                raise ValueError(self._not_a_record(state, rev, record_id))
            if old.get("superseded_by"):
                raise ValueError(f"Record {record_id} was superseded by {old['superseded_by']}; correct the latest version.")
            # Reads withhold the content of a record a withdrawal reached; a write must neither return it nor carry
            # it forward under the remaining sources, as if those were what it rested on.
            _refuse_affected(state, record_id, "corrected")
            new = {k: v for k, v in old.items() if k not in ("base_revision", "superseded_by", "supersedes",
                                                               "correction_reason")}
            new.update(changes)
            if new["kind"] == "decision":
                new = self._corrected_decision(state, old, new, changes, approval, approved_by, approval_sources)
            elif approval != "none":
                raise ValueError("Only decisions take approval here.")
            for field in ("subject", "text"):
                _required(new[field], field)
            if not isinstance(new["sources"], list) or not new["sources"]:
                raise ValueError("Include at least one source reference.")
            if new["kind"] == "decision":
                _decision_rules(new["status"], new.get("proposed_by"), new.get("decided_by"))
            elif set(changes) & {"status", "proposed_by", "decided_by", "rationale", "alternatives"}:
                raise ValueError("Only decisions take status, attribution, rationale or alternatives.")
            if "verification" in changes and new["kind"] != "outcome":
                raise ValueError("Only outcomes take verification.")
            self._check_sources(state, rev, new["sources"], new["domain"])
            if new["domain"] == "recipes":
                references = [s[len(new["subject"]) + 1:] for s in new["sources"] if s.startswith(new["subject"] + "@")]
                if len(references) != 1:
                    raise ValueError("Use the bare recipe ID as subject and include exactly one recipe_id@revision_id in sources.")
                recipe_domain.validate_ref(state, rev, new["subject"], references[0])
            for key in (*provenance.STATED, "writer"):
                new.pop(key, None)
            new.update(source_id=operation_id, supersedes=record_id, correction_reason=reason, base_revision=rev,
                       **provenance.stamp())
            events[operation_id] = new
            events[record_id] = {**old, "superseded_by": operation_id}
            return new

        requested = ({"approval": approval, "approved_by": approved_by, "approval_sources": approval_sources}
                     if approval != "none" else {})
        return self._write(operation_id, {"tool": "correct_record", "record_id": record_id, "reason": reason,
                                          **changes, **requested}, expected_revision, apply)

    def _corrected_decision(self, state, old, new, changes, approval, approved_by, approval_sources):
        if approval != "explicit":
            if old.get("approval") == "explicit":
                raise PermissionError("The user approved this decision, so it changes only with their word, passed with "
                                      "approval='explicit'. " + record_approval.CITE)
            if record_approval.decision_level(old) == "explicit":
                # Saved before levels: nobody recorded whose words it rests on, so an attended agent may still fix it.
                record_approval.refuse_unattended(self.unattended, "Changing a decision the user made")
            if old["status"] == "proposed" and new["status"] != "proposed":
                record_approval.refuse_unattended(self.unattended, "Answering a proposed decision")
        details, stored = self._decision_approval(new["status"], new.get("decided_by"), approval, approved_by,
                                                  approval_sources)
        # A new version never inherits an approval: it covers what was asked, not what an agent wrote since.
        kept = {k: v for k, v in new.items() if k not in ("approval", "approved_by", "approval_sources")}
        kept.update(details)
        kept.update(stored(state))
        if approval == "explicit" and isinstance(kept["sources"], list):
            kept["sources"] = [*kept["sources"], *(s for s in approval_sources if s not in kept["sources"])]
        return kept

    def _not_a_record(self, state, rev, record_id):
        """Say what an ID given to correct_record is when it is not a saved record, and which tool corrects it."""
        if record_id in task_domain.rows(state, rev):
            return "That is a task ID, which correct_record does not change. Use update_task to correct a task."
        if entity_domain.canonical(state, record_id):
            return ("That is a place, person or other entity handle. Use correct_entity to rename it, remove a "
                    "wrong name or retire it, or confirm_identity to merge it into the right handle.")
        if record_id in state.get("inputs", {}):
            return ("That is an input's source ID. Inputs are not corrected in place: capture the corrected text "
                    "with capture_input and version_of_source_id set to this ID, or withdraw it with withdraw_input.")
        if record_id in state.get("withdrawn_inputs", {}):
            return "That input was withdrawn."
        if re.fullmatch(r"cl-[0-9a-f]{24}", record_id):
            return ("That is a claim ID, which correct_record does not change. update_claim changes its fields, "
                    "citing the saved source that shows the change; correct_claim replaces its value when the user "
                    "says it is wrong, citing their saved words; retire_claims takes a duplicate or a split claim out "
                    "of force.")
        return ("Supply the ID of a saved record in this workspace: the source_id of an observation, decision, "
                "feedback, outcome or proposal, as returned when it was saved or by get_context.")

    def report_outcome(self, operation_id: str, domain: str, subject: str, text: str,
                       sources: list[str], expected_revision: str,
                       verification: Literal["reported", "verified"] = "reported") -> dict[str, Any]:
        """Record an outcome. Mark verified only when the cited evidence establishes it."""
        if verification not in ("reported", "verified"):
            raise ValueError("Unknown verification status.")
        return self._record("outcome", operation_id, domain, subject, text, sources,
                            expected_revision, verification=verification)

    def propose_improvement(self, operation_id: str, domain: str, subject: str, text: str,
                            sources: list[str], expected_revision: str) -> dict[str, Any]:
        """Capture an evidence-linked suggestion for improving a capability."""
        return self._record("improvement_proposal", operation_id, domain, subject, text, sources, expected_revision)

    def propose_operation(self, operation_id: str, action: str, arguments: dict[str, Any],
                          expected_revision: str) -> dict[str, Any]:
        """Validate and preview a registered inventory or recipes operation (see discover's
        registered_operations). Use the receipt revision for execution."""
        domains = {**{a: "inventory" for a in inventory_domain.ACTIONS}, **{a: "recipes" for a in recipe_domain.ACTIONS}}
        if action not in domains:
            raise ValueError(f"Unsupported operation {action!r}. Registered operations: inventory "
                             f"{', '.join(inventory_domain.ACTIONS)}; recipes {', '.join(recipe_domain.ACTIONS)}. "
                             "If none fits, record what the user said rather than dropping it: inventory capture "
                             "(a pending observation), or capture_observation. To remove a captured input, use "
                             "withdraw_input.")
        module = inventory_domain if domains[action] == "inventory" else recipe_domain
        def apply(state, rev):
            _refuse_taken(state, operation_id)
            preview = module.preview(state, rev, action, arguments)
            proposal = {"proposal_id": operation_id, "domain": domains[action], "action": action,
                        "arguments": arguments, "preview": preview, "base_revision": rev, "approval": "proposed"}
            state.setdefault("proposals", {})[operation_id] = proposal
            return proposal
        return self._write(operation_id, {"tool": "propose_operation", "action": action,
                                         "arguments": arguments}, expected_revision, apply)

    def execute_operation(self, operation_id: str, proposal_id: str, expected_revision: str,
                          confirmed: bool, approved_by: str | None = None,
                          approval_sources: list[str] | None = None) -> dict[str, Any]:
        """Execute a previously reviewed proposal on an execution-enabled connection, once the user said yes to
        its preview. Save your question and their yes with capture_input(trust='trusted'), cite its source ID in
        approval_sources and name them in approved_by (their entity handle). Saving inputs does not make the
        preview stale; any other change does, and then needs a fresh preview."""
        if not self.can_execute or confirmed is not True:
            raise PermissionError("Execution requires a trusted writable profile and confirmation.")
        record_approval.refuse_unattended(self.unattended, "Executing an operation")
        record_approval.checked(approved_by, approval_sources)

        def apply(state, rev):
            proposal = state.get("proposals", {}).get(proposal_id)
            receipt = self.store.receipt(proposal_id)
            if (not proposal or not receipt or proposal.get("executed_by")
                    or not self._only_inputs_since(state, receipt["revision"], rev)):
                raise ValueError("Missing or stale proposal. Request a fresh preview.")
            approval = record_approval.verified(state, approved_by, approval_sources)
            module = recipe_domain if proposal.get("domain") == "recipes" else inventory_domain
            outcome = module.apply_operation(state, rev, proposal["action"], proposal["arguments"])
            proposal.update(executed_by=operation_id, **approval)
            return {"proposal_id": proposal_id, "outcome": outcome, **approval}

        return self._write(operation_id, {"tool": "execute_operation", "proposal_id": proposal_id,
                                          "approved_by": approved_by, "approval_sources": approval_sources},
                           expected_revision, apply)

    def _only_inputs_since(self, state, previewed, revision):
        """Whether the workspace is as the preview showed it, apart from saved inputs such as the user's yes."""
        if previewed == revision:
            return True
        def rest(value):
            return {k: v for k, v in value.items() if k != "inputs"}
        return (rest(self.store.historical_state(previewed)) == rest(state)
                and all(path.startswith("inputs/") for path in self.store.changed_paths(previewed, revision)))
