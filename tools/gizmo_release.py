#!/usr/bin/env python3
"""Prepare a release and check that the checkout is ready to be tagged. See docs/RELEASING.md.

    python tools/gizmo_release.py prepare VERSION [--date YYYY-MM-DD]
    python tools/gizmo_release.py check [--tag vVERSION]

prepare writes the version to pyproject.toml, the runtime VERSION and BUILD.json and the README status line,
and moves everything under **Unreleased** in CHANGELOG.md into a section for the version with the date. If
the changelog already has a section for that version (one that was prepared and never published), the
unreleased entries go to the top of it and its "not yet published" paragraph is removed. It changes files
only: it makes no commit, tag or release, and it does not write the release notes in docs/releases/.

check fails unless the three version files agree, the changelog has a dated section for the version and
nothing under Unreleased, and docs/releases/VERSION.md exists and is no longer marked as a draft. With
--tag it also fails unless the tag is `v` followed by the version.
"""
import argparse
import datetime
import json
from pathlib import Path
import re
import sys
import tomllib

REPOSITORY = Path(__file__).resolve().parents[1]
VERSION = re.compile(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+|\.dev\d+)?")
UNRELEASED = "## Unreleased\n"
STATUS = re.compile(r"(\*\*Status:\*\* `)[^`]+(`)")


class ReleaseError(Exception):
    pass


def _paths(root):
    runtime = root / "src" / "gizmo_core" / "runtime"
    return root / "pyproject.toml", runtime / "VERSION", runtime / "BUILD.json", root / "CHANGELOG.md", root / "README.md"


def _sections(changelog):
    """The text before Unreleased, the entries under it, and everything from the next heading on."""
    if changelog.count(UNRELEASED) != 1:
        raise ReleaseError("CHANGELOG.md needs exactly one `## Unreleased` heading.")
    head, rest = changelog.split(UNRELEASED)
    following = re.search(r"^## ", rest, re.MULTILINE)
    cut = following.start() if following else len(rest)
    return head, rest[:cut].strip("\n"), rest[cut:]


def versions(root=REPOSITORY):
    pyproject, version_file, build, _, _ = _paths(root)
    return {"pyproject.toml": tomllib.loads(pyproject.read_text())["project"]["version"],
            "runtime/VERSION": version_file.read_text().strip(),
            "runtime/BUILD.json": json.loads(build.read_text())["version"]}


def prepare(version, date, root=REPOSITORY):
    if not VERSION.fullmatch(version):
        raise ReleaseError(f"`{version}` is not a version like 1.2.3, 1.2.3rc1 or 1.2.3.dev4.")
    try:
        datetime.date.fromisoformat(date)
    except ValueError:
        raise ReleaseError(f"`{date}` is not a date like 2026-01-31.") from None
    pyproject, version_file, build, changelog, readme = _paths(root)
    head, entries, rest = _sections(changelog.read_text())
    heading = re.search(rf"^## {re.escape(version)}(?: \(([^)]*)\))?\n", rest, re.MULTILINE)
    if heading and heading.group(1):
        raise ReleaseError(f"CHANGELOG.md already has {version} dated {heading.group(1)}: it was released. "
                           "Choose the next version.")
    if not entries and not heading:
        raise ReleaseError("Nothing is under Unreleased in CHANGELOG.md, so there is nothing to release.")
    if heading:
        # A section prepared earlier and never published: date it and put the newer entries first.
        body = rest[heading.end():]
        body = re.sub(r"\A\n*Prepared, not yet published:.*?\n\n", "\n", body, count=1, flags=re.DOTALL)
        section = f"## {version} ({date})\n\n" + (entries + "\n\n" if entries else "") + body.lstrip("\n")
        rest = rest[:heading.start()] + section
    else:
        rest = f"## {version} ({date})\n\n{entries}\n\n" + rest
    changelog.write_text(f"{head}{UNRELEASED}\n{rest}")

    text, count = re.subn(r'(?m)^version = "[^"]+"$', f'version = "{version}"', pyproject.read_text(), count=1)
    if not count:
        raise ReleaseError("pyproject.toml has no `version = \"...\"` line.")
    pyproject.write_text(text)
    version_file.write_text(version + "\n")
    stamp = json.loads(build.read_text())
    stamp["version"] = version
    build.write_text(json.dumps(stamp, indent=2) + "\n")
    text, count = STATUS.subn(rf"\g<1>{version}\g<2>", readme.read_text(), count=1)
    if count:
        readme.write_text(text)
    return [] if count else ["README.md has no **Status:** line with the version; update the README by hand."]


def check(tag=None, root=REPOSITORY):
    problems = []
    found = versions(root)
    version = found["pyproject.toml"]
    if len(set(found.values())) != 1:
        problems.append(f"The version files disagree: {found}.")
    if tag is not None and tag != f"v{version}":
        problems.append(f"The tag is {tag}, and the version is {version}: the tag must be v{version}.")
    _, entries, rest = _sections(_paths(root)[3].read_text())
    if entries:
        problems.append("CHANGELOG.md still has entries under Unreleased; run `tools/gizmo_release.py prepare`.")
    if not re.search(rf"^## {re.escape(version)} \(\d{{4}}-\d{{2}}-\d{{2}}\)$", rest, re.MULTILINE):
        problems.append(f"CHANGELOG.md has no `## {version} (YYYY-MM-DD)` section.")
    notes = root / "docs" / "releases" / f"{version}.md"
    if not notes.is_file():
        problems.append(f"docs/releases/{version}.md, the release notes, doesn't exist.")
    elif re.search(r"draft", "\n".join(notes.read_text().splitlines()[:4]), re.IGNORECASE):
        problems.append(f"docs/releases/{version}.md is still marked as a draft in its first lines.")
    return version, problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    preparing = commands.add_parser("prepare", help="Write the version and date the changelog section.")
    preparing.add_argument("version")
    preparing.add_argument("--date", default=datetime.date.today().isoformat(), help="Release date (default today).")
    checking = commands.add_parser("check", help="Fail unless the checkout is ready to be tagged.")
    checking.add_argument("--tag", help="The tag being released, such as v1.2.3.")
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            for note in prepare(args.version, args.date):
                print(f"Note: {note}")
            print(f"Prepared {args.version} ({args.date}). Next: write docs/releases/{args.version}.md, run "
                  "`python tools/gizmo_release.py check`, and open a pull request. See docs/RELEASING.md.")
            return
        version, problems = check(args.tag)
    except ReleaseError as exc:
        parser.exit(1, f"release: {exc}\n")
    if problems:
        parser.exit(1, "release: not ready:\n" + "".join(f"  - {problem}\n" for problem in problems))
    print(f"ok: {version} is ready to be tagged v{version}.")


if __name__ == "__main__":
    main()
