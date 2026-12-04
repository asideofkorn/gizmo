"""Replay a scripted recipe conversation over stdio MCP against a disposable local copy."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import date
import json
import hashlib
from pathlib import Path
import sys
import tempfile
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from store import Store
from workspace_seed import git, MANIFEST


@asynccontextmanager
async def session(workspace, writable=False):
    args = [str(Path(__file__).with_name("gateway.py").resolve()), "--workspace", str(workspace)]
    if writable:
        args.append("--write")
    async with stdio_client(StdioServerParameters(command=sys.executable, args=args + ["serve"])) as streams:
        async with ClientSession(*streams) as client:
            await client.initialize()
            yield client


async def replay(workspace, query):
    source = Store(workspace)
    revision, _ = source.read()
    tools = []
    async def call(client, tool, **args):
        result = await client.call_tool(tool, args)
        if result.isError or not isinstance(result.structuredContent, dict):
            raise ValueError(f"{tool} failed: {result.content}")
        tools.append(tool)
        return result.structuredContent

    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp)
        git(copy, "init", "-q", "--template=", "-b", "replay")
        git(copy, "fetch", "-q", "--no-tags", "--", str(source.root), revision)
        git(copy, "update-ref", "HEAD", revision)
        def seed_hashes():
            _, snapshot = Store(copy).read()
            return {path: hashlib.sha256(snapshot.read_bytes(path)).hexdigest()
                    for path in snapshot.read_json(MANIFEST)["files"]}

        before = seed_hashes()
        run = "replay-" + uuid4().hex
        async with session(copy, writable=True) as writer:
            discovery = await call(writer, "discover", task="Capture a recipe verbatim and log one cooking observation",
                       domain="recipes")
            context = await call(writer, "get_context", query=query, domain="recipes")
            matches = [row for row in context["matches"] if row["kind"] == "recipe"]
            if len(matches) != 1:
                raise ValueError("Choose a query that identifies exactly one saved recipe.")
            recipe = matches[0]
            record = recipe["source"]
            body = record.get("original_text")
            if not body or not record.get("attribution"):
                raise ValueError("This replay requires attributed source text in the saved recipe.")
            raw = await call(writer, "capture_input", operation_id=run + "-input", title=recipe["name"],
                             input_type="recipe", content=body, coverage="excerpt", author=record["attribution"],
                             source_url=record.get("url"), captured=date.today().isoformat(),
                             tags=["replay"], expected_revision=context["revision"])
            raw_id = raw["result"]["source_id"]
            pinned = recipe["id"] + "@" + recipe["revision_id"]
            note = dict(operation_id=run + "-note", domain="recipes", subject=recipe["id"],
                        text="Simulated cook: I used less oil this time.", sources=[pinned, raw_id],
                        expected_revision=raw["revision"])
            first = await call(writer, "capture_observation", **note)
            repeated = await call(writer, "capture_observation", **note)
        async with session(copy) as reader:
            exact = await call(reader, "get_context", query=raw_id, domain="inputs")
            result = await call(reader, "get_context", query=recipe["id"], domain="recipes")
        recovered = [r for r in exact["matches"] if r["source_id"] == raw_id and r.get("content") == body
                     and r["revision"] == raw["revision"]]
        observations = [r for r in result["matches"] if r["source_id"] == note["operation_id"]]
        canonical = [r for r in result["matches"] if r["source_id"] == recipe["id"] and r["kind"] == "recipe"]
        if (len(recovered) != 1 or first != repeated or result["revision"] != first["revision"]
                or len(observations) != 1 or observations[0]["sources"] != note["sources"]
                or observations[0]["text"] != note["text"] or len(canonical) != 1
                or canonical[0]["revision_id"] != recipe["revision_id"]):
            raise ValueError("Replay did not recover the expected evidence and receipt.")
        if seed_hashes() != before:
            raise ValueError("Seed files changed during the replay.")
        return {"status": "passed", "tools": tools, "discovery_suggestions": discovery["guidance"]["suggested_tools"],
                "recipe_reference": pinned, "canonical_files_preserved": True,
                "observation_id": first["result"]["source_id"], "retry_receipt_matched": True,
                "raw_input_path": raw["result"]["path"], "raw_source_id": raw_id,
                "verbatim_round_trip": True, "distinct_observations": len(observations),
                "starting_revision": revision, "disposable_final_revision": result["revision"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--query", required=True)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(replay(args.workspace, args.query)), indent=2))
