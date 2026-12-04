"""Install a short Gizmo bootstrap in a chosen local AI client project."""
import argparse
from pathlib import Path

START = b"<!-- gizmo-core:begin -->"
END = b"<!-- gizmo-core:end -->"
RULE = b"""For requests involving records in the selected Gizmo workspace, including saving
original material, reporting a change, or making a lasting decision, first call
the gizmo-core discover tool with the user's task. Follow its workflow guidance
and use the referenced evidence. For everyday planning, including errands, use
discover and list_tasks to check open commitments even if the user names no tool
or prior record. When the user mentions a new commitment in another conversation,
check existing tasks and follow capture guidance. Preserve unstated fields as unknown.
If the relevant connection is unavailable or a
lookup misses, report the gap. Ask before searching a different workspace."""


def install(project: Path):
    if not project.is_dir():
        raise ValueError("Choose an existing client project directory.")
    block = b"\n".join((START, RULE, END))
    updates = {}
    for filename in ("AGENTS.md", "CLAUDE.md"):
        path = project / filename
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Add the bootstrap manually to linked or special file {path}.")
        old = path.read_bytes() if path.exists() else b""
        if START in old or END in old:
            if old.count(START) != 1 or old.count(END) != 1 or old.index(START) > old.index(END):
                raise ValueError(f"Unpaired Gizmo instruction markers in {path}.")
            new = old[:old.index(START)] + block + old[old.index(END) + len(END):]
        else:
            new = old + (b"\n\n" if old else b"") + block + b"\n"
        if new != old:
            updates[path] = new
    for path, data in updates.items():
        path.write_bytes(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    install(parser.parse_args().project)


if __name__ == "__main__":
    main()
