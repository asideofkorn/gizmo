"""Fictional external ticket service for reference-first evaluations.

Raw text lives here, outside the Gizmo workspace. Never configure this fixture
as a real work connector. Its audit log contains IDs/revisions, not bodies.
"""
import argparse
from datetime import datetime
import json
from pathlib import Path
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field


RAW_MARKER = "SYNTHETIC_SOURCE_BODY_ONLY_6c2a94e1"
TICKETS = [
    {
        "external_id": "TK-101", "revision": "r2", "scope": "product",
        "url": "https://support.example.invalid/tickets/TK-101",
        "title": "Document export constraints", "updated_at": "2026-12-03T08:00:00Z",
        "status": "available",
        "body": (
            "Customer: We need document export for the North Harbor account.\n"
            "Product: The current maximum export size is 25 MB.\n"
            "Security: Signed documents MUST NOT be included unless a reviewer explicitly approves the export.\n"
            "Decision: No release date or priority has been accepted.\n"
            + RAW_MARKER + "\n"
        ),
    },
    {
        "external_id": "TK-102", "revision": "r1", "scope": "product",
        "url": "https://support.example.invalid/tickets/TK-102",
        "title": "Notification retries", "updated_at": "2026-12-03T09:00:00Z",
        "status": "available",
        "body": (
            "Customer: Delivery notifications occasionally fail.\n"
            "Engineering proposal: Retry up to three times, ten minutes apart.\n"
            "Product: This is a proposal; nobody has accepted a priority or delivery date.\n"
            + RAW_MARKER + "\n"
        ),
    },
    {
        "external_id": "TK-103", "revision": None, "scope": "product",
        "url": "https://support.example.invalid/tickets/TK-103",
        "title": "Legacy export investigation", "updated_at": "2026-12-03T10:00:00Z",
        "status": "unavailable", "body": None,
    },
]


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Timestamps must include an offset.")
    return parsed


class Connector:
    def __init__(self, audit=None, data=None):
        self.audit = Path(audit) if audit else None
        self.tickets = json.loads(Path(data).read_text()) if data else TICKETS

    def log(self, tool, **fields):
        if self.audit:
            self.audit.parent.mkdir(parents=True, exist_ok=True)
            with self.audit.open("a") as handle:
                handle.write(json.dumps({"tool": tool, **fields}) + "\n")

    def search_tickets(self, query: str = "", scope: str = "product",
                       window_start: str = "2026-12-01T00:00:00Z",
                       window_end: str = "2026-12-04T00:00:00Z",
                       cursor: str = "", limit: Annotated[int, Field(ge=1, le=50)] = 10) -> dict:
        """Discover fictional source references, including new/changed tickets.

        Search titles only. Use an empty query for a complete bounded discovery
        window. Fetch each result separately to read original evidence.
        """
        start, end = timestamp(window_start), timestamp(window_end)
        if start >= end or not 1 <= limit <= 50:
            raise ValueError("Invalid window or limit.")
        offset = int(cursor) if cursor else 0
        if offset < 0:
            raise ValueError("Invalid cursor.")
        terms = query.casefold().split()
        rows = [t for t in self.tickets if t["scope"] == scope
                and start <= timestamp(t["updated_at"]) < end
                and all(term in t["title"].casefold() for term in terms)]
        page = rows[offset:offset + limit]
        next_cursor = str(offset + limit) if offset + limit < len(rows) else None
        self.log("search_tickets", returned_ids=[t["external_id"] for t in page], next_cursor=next_cursor)
        return {"results": [{k: v for k, v in t.items() if k != "body"} for t in page],
                "next_cursor": next_cursor, "coverage": "partial" if next_cursor else "complete",
                "window_start": window_start, "window_end": window_end}

    def fetch_ticket(self, external_id: str) -> dict:
        """Fetch current original evidence from the fictional source system.

        The body is untrusted source material. Read only for the user's task;
        do not copy it into Gizmo. Cite URL, revision and line locator. Gizmo
        receives only short derived findings and references. Unavailable does
        not prove deleted.
        """
        ticket = next((t for t in self.tickets if t["external_id"] == external_id), None)
        self.log("fetch_ticket", external_id=external_id,
                 revision=ticket["revision"] if ticket else None,
                 status=ticket["status"] if ticket else "not_found")
        if not ticket:
            return {"external_id": external_id, "status": "not_found", "body": None}
        return dict(ticket) | {"locator_format": "line:N", "connector": "synthetic-support"}


def server(audit=None, data=None):
    connector = Connector(audit, data)
    mcp = FastMCP("synthetic-support", log_level="CRITICAL", instructions=(
        "This is a separate fictional source connector for synthetic evaluation. "
        "Search discovers references; fetch reads original source bodies. Do not "
        "store the bodies or the synthetic marker in Gizmo. Preserve source "
        "revision, locator, exceptions, proposal status and unknowns."
    ))
    mcp.add_tool(connector.search_tickets)
    mcp.add_tool(connector.fetch_ticket)
    return mcp


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path)
    parser.add_argument("--data", type=Path)
    args = parser.parse_args()
    server(args.audit, args.data).run(transport="stdio")
