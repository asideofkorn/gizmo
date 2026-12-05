"""MCP behavior hints for workspace tools. Permissions are enforced separately."""

from mcp.types import ToolAnnotations


def read_annotations() -> ToolAnnotations:
    return ToolAnnotations(readOnlyHint=True, openWorldHint=False)


def mutation_annotations(*, destructive: bool = True) -> ToolAnnotations:
    # Every annotated mutation accepts an operation ID. Replays within its
    # original authorization/actor scope do not publish another effect.
    return ToolAnnotations(readOnlyHint=False, destructiveHint=destructive,
                           idempotentHint=True, openWorldHint=False)
