"""Workspace-owned tasks with a pinned source and append-only status history."""
from datetime import date, datetime, timezone
import hashlib
import json
import re

import provenance

OBSERVATIONS = "personal/inventory/observations.json"
STATUS = {"open", "completed"}


def _id(source_id, locator=None):
    # Without a locator a source holds one task, keeping existing task IDs stable.
    key = source_id if locator is None else source_id + "\n" + locator
    return "task-" + hashlib.sha256(key.encode()).hexdigest()


# Apps retype typographic quotes and dashes as plain ones; the quoted words are unchanged.
PUNCTUATION = str.maketrans({"‘": "'", "’": "'", "‚": "'", "‛": "'", "′": "'",
                             "“": '"', "”": '"', "„": '"', "‟": '"', "″": '"',
                             "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-",
                             "―": "-", "−": "-", "…": "..."})


def _normalize(text):
    return " ".join(text.translate(PUNCTUATION).casefold().split())


def _observations(state):
    if OBSERVATIONS not in state.paths(OBSERVATIONS):
        return {}
    document = json.loads(state.read_bytes(OBSERVATIONS))
    if (not isinstance(document, dict) or document.get("schema_version") != 1
            or not isinstance(document.get("records"), list)):
        raise ValueError("Unsupported inventory observation format.")
    rows = {}
    for row in document["records"]:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                or not isinstance(row.get("raw", ""), str)):
            raise ValueError("Invalid inventory observation record.")
        if row["id"] in rows:
            raise ValueError("Duplicate inventory observation ID.")
        rows[row["id"]] = row
    return rows


def _history(status, revision, op, timestamp, writer=None):
    # Each change says who made it; a later change never inherits an earlier writer. A change no write
    # made (an open entry derived from an older observation) passes provenance.unknown().
    return {"status": status, "base_revision": revision, "operation_id": op, "at": timestamp,
            "writer": writer or provenance.current()}


def _row(source_id, revision, path, title, context, priority, due_date, history, locator=None, evidence=None):
    row = {"domain": "tasks", "task_id": _id(source_id, locator), "source_id": source_id,
           "source_revision": revision, "source_path": path, "title": title, "context": context,
           "status": history[-1]["status"], "priority": priority, "due_date": due_date, "history": history}
    if locator is not None:
        row["locator"] = locator
    row.update(evidence or {})
    return row


def rows(state, revision):
    withdrawn = state.get("withdrawn_records", {})
    tasks = {k: v for k, v in state.get("personal_tasks", {}).items() if k not in withdrawn}
    source_rev = None
    for source_id, obs in _observations(state).items():
        raw = obs.get("raw", "")
        # Legacy pending observations also include reconciliation notes. Only the
        # explicit separate-task marker designates an existing personal commitment.
        if (obs.get("kind") != "observation" or obs.get("status") != "pending"
                or not raw.casefold().startswith("pending separate task:") or _id(source_id) in tasks
                or _id(source_id) in withdrawn):
            continue
        # Pinning walks the workspace history, so do it only once a task needs it.
        source_rev = source_rev or state.source_revision(OBSERVATIONS)
        tasks[_id(source_id)] = _row(source_id, source_rev, OBSERVATIONS, raw, None,
                                    obs.get("priority"), obs.get("due_date"),
                                    [_history("open", source_rev, None, obs.get("captured_at"),
                                              provenance.unknown())])
    return tasks


SUMMARY_NOTE = (
    "Every matching task is listed, each with task_id, title and status. due_date and priority appear only when recorded. "
    "has_context marks a task with more to read. row_fields_left_out names every field not shown. "
    "Read them with find_tasks(query=<task_id>) before citing a task or relying on its details.")


def _summary(row):
    short = {key: row[key] for key in ("task_id", "title", "status")}
    short.update({key: row[key] for key in ("due_date", "priority") if row.get(key) is not None})
    if row.get("context"):
        short["has_context"] = True
    return short


def select(state, revision, query=None, status=None, detail="full"):
    if detail not in ("full", "summary"):
        raise ValueError("Expected detail full or summary.")
    if status is not None and status not in STATUS:
        raise ValueError("Expected open or completed.")
    candidates = list(rows(state, revision).values())
    if status:
        candidates = [row for row in candidates if row["status"] == status]
    if query is not None:
        exact = [r for r in candidates if query in (r["task_id"], r["source_id"])]
        tokens = set(re.findall(r"\w+", query.casefold())) - {
            "a", "about", "an", "and", "any", "are", "at", "do", "for", "have", "i", "in", "is",
            "me", "my", "of", "on", "or", "should", "the", "there", "this", "to", "what", "with"}
        def score(row):
            searchable = " ".join((row["title"], row["source_id"], row["context"] or ""))
            return len(tokens.intersection(re.findall(r"\w+", searchable.casefold())))
        candidates = exact or [r for r in sorted(candidates, key=score, reverse=True) if score(r)]
    result = {"revision": revision, "matches": candidates, "status": (
        "no_match" if not candidates else "ambiguous" if query and len(candidates) > 1 else "candidates")}
    if detail == "summary":
        shown = {"task_id", "title", "status", "due_date", "priority"}
        result.update(matches=[_summary(row) for row in candidates], detail="summary", total=len(candidates),
                      detail_note=SUMMARY_NOTE, row_fields_left_out=sorted({key for row in candidates for key in row} - shown))
    return result


def evidence(state, task):
    """Return the exact pinned evidence when an agent opens a task by ID."""
    if task["source_id"] in state.get("withdrawn_inputs", {}):
        return {"withdrawn": True}
    raw = state.source_bytes(task["source_path"], task["source_revision"])
    if task["source_path"] == OBSERVATIONS:
        record, = [r for r in json.loads(raw)["records"] if r["id"] == task["source_id"]]
        return {"record": record}
    _, separator, content = raw.partition(b"\n---\n")
    if not separator:
        raise ValueError("Pinned input has no content delimiter.")
    return {"content": content.decode("utf-8")}


def capture(core, state, revision, op, source_id, source_revision, title, context, priority, due_date,
            locator=None, priority_evidence=None, due_evidence=None):
    if not all(isinstance(v, str) and v.strip() for v in (source_id, title, source_revision)):
        raise ValueError("Supply a source ID, its revision, and a task title.")
    for value, field in ((context, "context"), (locator, "locator"),
                         (priority_evidence, "priority_evidence"), (due_evidence, "due_evidence")):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"Supply {field} text or omit it.")
    if priority is not None and priority not in {"low", "normal", "high"}:
        raise ValueError("Expected low, normal, high, or no priority.")
    if due_date is not None and date.fromisoformat(due_date).isoformat() != due_date:
        raise ValueError("Use a YYYY-MM-DD due date.")
    if priority is not None and priority_evidence is None:
        raise ValueError("Supply priority only when the source states it, with its exact words in priority_evidence. "
                         "Otherwise omit priority so it stays unknown.")
    if due_date is not None and due_evidence is None:
        raise ValueError("Supply a due date only when the source states it, with its exact words in due_evidence. "
                         "Otherwise omit due_date so it stays unknown.")
    if source_id in state.get("withdrawn_inputs", {}):
        raise ValueError("This input was withdrawn; it cannot support a new task.")
    tasks = state.setdefault("personal_tasks", {})
    inputs = state.get("inputs", {})
    task_id = _id(source_id, locator)
    if source_id in inputs:
        # Only saved tasks can share an input's task ID, so skip listing the tree and reading inventory.
        existing = tasks.get(task_id) if task_id not in state.get("withdrawn_records", {}) else None
    else:
        existing = rows(state, revision).get(task_id)
    if existing is not None:
        raise ValueError("This source already has a task" + (" at this locator" if locator else "")
                         + f": {existing['task_id']} ({existing['status']}). Read its history with find_tasks "
                         "and correct it with update_task, or supply "
                         + ("a different locator" if locator else "a locator") + " for a different commitment.")
    if source_id in inputs:
        source, = core._raw_inputs(state, source_id)
        if source["revision"] != source_revision:
            raise ValueError(f"source_revision must be this input's own revision, {source['revision']} (the revision "
                             "its capture_input returned, or expansion.revision in its get_context match), not the "
                             "workspace revision.")
        path = source["path"]
        text = source["content"]
    else:  # an inventory observation
        if source_id not in _observations(state) or source_revision not in (revision, state.source_revision(OBSERVATIONS)):
            raise ValueError("Unknown source or stale revision. Supply an input source ID or an inventory "
                             "observation ID with its current revision.")
        if locator is not None:
            raise ValueError("An inventory observation holds one task; omit the locator.")
        path = OBSERVATIONS
        text = _observations(state)[source_id].get("raw", "")
    quoted = _quoted(text, priority_evidence=priority_evidence, due_evidence=due_evidence)
    history = [_history("open", revision, op, datetime.now(timezone.utc).isoformat())]
    row = _row(source_id, source_revision, path, title, context, priority, due_date, history, locator, quoted)
    tasks[row["task_id"]] = row
    return row


def _quoted(text, **evidence):
    quoted = {}
    for field, value in evidence.items():
        if value is not None:
            if _normalize(value) not in _normalize(text):
                raise ValueError(f"The {field} text does not appear in the pinned source. Quote its exact words.")
            quoted[field] = value
    return quoted


def _source_text(core, state, task):
    if task["source_id"] in state.get("withdrawn_inputs", {}):
        raise ValueError("This task's input was withdrawn; no new evidence can be quoted from it.")
    if task["source_id"] in state.get("inputs", {}):
        return core._raw_inputs(state, task["source_id"])[0]["content"]
    return _observations(state).get(task["source_id"], {}).get("raw", "")


def update(core, state, revision, op, task_id, reason, changes, clear):
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Supply a reason for the change.")
    row = rows(state, revision).get(task_id)
    if row is None:
        raise ValueError("Supply an exact task ID from this workspace.")
    if not changes and not clear:
        raise ValueError("Supply at least one field to change or clear.")
    unknown = set(clear) - {"priority", "due_date", "context"}
    if unknown:
        raise ValueError("Only priority, due_date and context can be cleared.")
    for value in changes.values():
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Changed fields need nonempty text.")
    if "priority" in changes and changes["priority"] not in {"low", "normal", "high"}:
        raise ValueError("Expected low, normal, high, or no priority.")
    if "due_date" in changes and date.fromisoformat(changes["due_date"]).isoformat() != changes["due_date"]:
        raise ValueError("Use a YYYY-MM-DD due date.")
    for field, evidence in (("priority", "priority_evidence"), ("due_date", "due_evidence")):
        if field in changes and evidence not in changes:
            raise ValueError(f"Supply {field} only when the source states it, with its exact words in {evidence}.")
        if evidence in changes and field not in changes:
            raise ValueError(f"Supply {evidence} together with {field}.")
    quoted = {}
    if "priority_evidence" in changes or "due_evidence" in changes:
        quoted = _quoted(_source_text(core, state, row), priority_evidence=changes.get("priority_evidence"),
                         due_evidence=changes.get("due_evidence"))
    updated = {**row, **{k: v for k, v in changes.items() if k not in quoted}, **quoted}
    for field in clear:
        updated[field] = None
        updated.pop({"priority": "priority_evidence", "due_date": "due_evidence"}.get(field, ""), None)
    changed = sorted({k for k in changes if not k.endswith("_evidence")} | set(clear))
    entry = {**_history(row["status"], revision, op, datetime.now(timezone.utc).isoformat()),
             "reason": reason, "changed": changed}
    updated["history"] = [*row["history"], entry]
    state.setdefault("personal_tasks", {})[task_id] = updated
    return updated


def transition(state, revision, op, task_id, status):
    if status not in STATUS:
        raise ValueError("Expected open or completed.")
    row = rows(state, revision).get(task_id)
    if row is None:
        raise ValueError("Supply an exact task ID from this workspace.")
    if row["status"] == status:
        raise ValueError("Task already has the requested status.")
    history = [*row["history"], _history(status, revision, op, datetime.now(timezone.utc).isoformat())]
    updated = {**row, "status": status, "history": history}
    state.setdefault("personal_tasks", {})[task_id] = updated
    return updated
