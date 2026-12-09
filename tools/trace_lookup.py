#!/usr/bin/env python3
"""Find the conversation that made a Gizmo save, from local Claude Code and Codex traces.

Read-only and offline: run it when you want to know where a saved record came from. It never runs
inside a Gizmo call. Every save has a unique operation ID, and agents pass it as a tool argument, so
it appears verbatim in the transcript of the conversation that made the save:

  - Claude Code keeps one JSONL transcript per session under ~/.claude/projects/<project>/<session>.jsonl.
  - Codex keeps one rollout JSONL per thread under ~/.codex/sessions/YYYY/MM/DD/, and a thread index
    (title, model) in ~/.codex/state_*.sqlite.

Give an operation ID (op-...) for the exact save, or a source/entity ID to list conversations that
mention it. Output is JSON: the saving conversation first ("role": "saved"), then mentions.
"""
import argparse
import glob
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{5,199}")


def _files(root):
    root = Path(root).expanduser()
    return sorted(root.rglob("*.jsonl")) if root.is_dir() else []


def _saved_pattern(ident):
    # operation_id as a JSON key, also inside a JSON-encoded string (Codex arguments): \"operation_id\":\"...\"
    return re.compile(r'operation_id\\?"\s*:\s*\\?"' + re.escape(ident) + r'\\?"')


def _scan(path, ident):
    """Return (saved, first_timestamp, records) for one trace file that contains ident, else None."""
    needle = ident.encode()
    saved_pattern = _saved_pattern(ident)
    saved, first, records = False, None, []
    with open(path, "rb") as handle:
        for raw in handle:
            if needle not in raw:
                if not records:
                    try:
                        records.append(json.loads(raw))  # keep the header line for metadata
                    except ValueError:
                        pass
                continue
            line = raw.decode("utf-8", "replace")
            if saved_pattern.search(line):
                saved = True
            try:
                row = json.loads(line)
            except ValueError:
                continue
            stamp = row.get("timestamp")
            if stamp and (first is None or stamp < first):
                first = stamp
    if first is None and not saved:
        return None
    return saved, first, records


def _first_user_text(path, limit=80):
    with open(path, "rb") as handle:
        for raw in handle:
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            message = row.get("message") if isinstance(row, dict) else None
            if row.get("type") == "user" and isinstance(message, dict) and isinstance(message.get("content"), str):
                text = message["content"].strip()
                if text and not text.startswith("<"):
                    return text[:limit]
    return None


def claude_hits(root, ident):
    hits = []
    for path in _files(root):
        found = _scan(path, ident)
        if not found:
            continue
        saved, first, _ = found
        hits.append({"app": "claude-code", "role": "saved" if saved else "mentioned", "session": path.stem,
                     "project": path.parent.name, "first_seen": first, "transcript": str(path),
                     "first_message": _first_user_text(path)})
    return hits


def _codex_threads(codex_root):
    index = {}
    for database in sorted(glob.glob(str(Path(codex_root).expanduser() / "state_*.sqlite"))):
        try:
            connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
            columns = {row[1] for row in connection.execute("pragma table_info(threads)")}
            wanted = [name for name in ("id", "title", "model", "cwd") if name in columns]
            if "id" in wanted:
                for row in connection.execute(f"select {', '.join(wanted)} from threads"):
                    index[row[0]] = dict(zip(wanted, row))
            connection.close()
        except sqlite3.Error:
            continue
    return index


def codex_hits(codex_root, ident):
    threads = None
    hits = []
    for path in _files(Path(codex_root).expanduser() / "sessions"):
        found = _scan(path, ident)
        if not found:
            continue
        saved, first, records = found
        meta = next((r.get("payload", {}) for r in records if r.get("type") == "session_meta"), {})
        thread = meta.get("id") or "-".join(path.stem.split("-")[-5:])  # rollout-<time>-<thread uuid>
        if threads is None:
            threads = _codex_threads(codex_root)
        info = threads.get(thread, {})
        hits.append({"app": "codex", "role": "saved" if saved else "mentioned", "session": thread,
                     "title": info.get("title"), "model": info.get("model"), "cwd": meta.get("cwd") or info.get("cwd"),
                     "first_seen": first or meta.get("timestamp"), "transcript": str(path)})
    return hits


def lookup(ident, claude_root="~/.claude/projects", codex_root="~/.codex"):
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        raise ValueError("Give an operation, source or entity ID.")
    hits = claude_hits(claude_root, ident) + codex_hits(codex_root, ident)
    hits.sort(key=lambda hit: (hit["role"] != "saved", hit.get("first_seen") or ""))
    return {"id": ident, "found": len(hits), "conversations": hits}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("id", help="Operation ID (op-...), source ID (input-...) or entity ID (ent-...).")
    parser.add_argument("--claude-root", default=os.environ.get("GIZMO_TRACE_CLAUDE_ROOT", "~/.claude/projects"))
    parser.add_argument("--codex-root", default=os.environ.get("GIZMO_TRACE_CODEX_ROOT", "~/.codex"))
    args = parser.parse_args()
    try:
        result = lookup(args.id, args.claude_root, args.codex_root)
    except ValueError as exc:
        parser.error(str(exc))
    json.dump(result, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
