#!/usr/bin/env python3
"""Build the release files and time the path a newcomer takes, from install to a first fact read back.

    python -m pip install build
    python tools/install_check.py [--budget SECONDS] [--pipx] [--dist DIR]

What it does, on invented data in a temporary home folder (never a real workspace):

1. Builds the sdist and the wheel from a clean copy of the tracked files and checks what is in them.
2. For each of the two files: makes a new virtual environment, installs the file with pip (its dependencies
   come from the package index, so this needs a network), runs `gizmo-core quickstart`, then connects the way
   an MCP client does, over stdio with the printed command, saves one fact and reads it back with its source ID.
3. With --pipx, does the same through `pipx install`, the install the README names.

It prints the seconds each step took. With --budget it fails if the wheel path, install through read-back,
took longer than that many seconds. --dist keeps the built files in DIR.

It is a CI job (see .github/workflows/test.yml) and the check to run before a release (docs/RELEASING.md).
tests/test_wheel_install.py covers the same path without a network, as part of the ordinary suite.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time
import tomllib
import zipfile

REPOSITORY = Path(__file__).resolve().parents[1]
RUNTIME_DATA = ("VERSION", "BUILD.json", "postgres_schema.sql", "quickstart.py", "gizmo_relay.py",
                "skills/capture/SKILL.md", "skills/gizmo-worker/SKILL.md")
# Development files that have no place in what a person installs.
NOT_SHIPPED = ("tests/", "tools/", "ops/", ".github/", "evals/", "provenance/", "docs/")
FACT = "The fern on the fictional balcony is called Wendell."

# Run by the new environment's own interpreter: an MCP client session over stdio, as an app would open one.
CLIENT = r'''
import asyncio, json, os, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    command, args, fact = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3]
    async with stdio_client(StdioServerParameters(command=command, args=args, env=dict(os.environ))) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()
            found = await session.call_tool("discover", {})
            assert not found.isError, found.content
            saved = await session.call_tool("capture_input", {
                "operation_id": "op-install-check-1", "title": "Fictional plant note", "input_type": "observation",
                "content": fact, "coverage": "full", "author": "Synthetic User", "captured": None,
                "tags": ["synthetic"], "expected_revision": found.structuredContent["revision"]})
            assert not saved.isError, saved.content
            source_id = saved.structuredContent["result"]["source_id"]
            read = await session.call_tool("get_context", {"query": "fern Wendell"})
            assert not read.isError, read.content
            matches = read.structuredContent["matches"]
            assert source_id in [match.get("source_id") for match in matches], matches
            print(source_id)

asyncio.run(main())
'''


class CheckFailed(Exception):
    pass


def run(*args, env=None, cwd=None):
    done = subprocess.run([str(arg) for arg in args], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          env=env, cwd=cwd, timeout=900)
    if done.returncode:
        raise CheckFailed(f"{' '.join(str(arg) for arg in args[:6])} ... exited {done.returncode}:\n"
                          f"{done.stdout[-3000:]}\n{done.stderr[-3000:]}")
    return done.stdout


def version():
    return tomllib.loads((REPOSITORY / "pyproject.toml").read_text())["project"]["version"]


def build(dist, scratch):
    """Build both files from a clean copy of the tracked files, so nothing local (build/, egg-info) leaks in."""
    source = scratch / "source"
    names = run("git", "-C", REPOSITORY, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    for name in filter(None, names):
        origin = REPOSITORY / name
        if origin.is_file():
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(origin, source / name)
    try:
        import build as _  # noqa: F401
    except ImportError:
        raise CheckFailed("This needs the `build` package: python -m pip install build") from None
    run(sys.executable, "-m", "build", "--sdist", "--wheel", "--outdir", dist, source)
    wheels, sdists = sorted(dist.glob("gizmo_core-*.whl")), sorted(dist.glob("gizmo_core-*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise CheckFailed(f"Expected one wheel and one sdist in {dist}, found {[p.name for p in dist.iterdir()]}")
    return wheels[0], sdists[0]


def check_contents(wheel, sdist):
    number = version()
    problems = []
    in_wheel = set(zipfile.ZipFile(wheel).namelist())
    with tarfile.open(sdist) as archive:
        in_sdist = {name.split("/", 1)[1] for name in archive.getnames() if "/" in name}
    for name, expected in ((wheel.name, f"gizmo_core-{number}-py3-none-any.whl"), (sdist.name, f"gizmo_core-{number}.tar.gz")):
        if name != expected:
            problems.append(f"{name} should be named {expected}")
    runtime = REPOSITORY / "src" / "gizmo_core" / "runtime"
    shipped = {path.relative_to(REPOSITORY / "src").as_posix() for path in runtime.rglob("*")
               if path.is_file() and "__pycache__" not in path.parts}
    shipped |= {f"gizmo_core/runtime/{name}" for name in RUNTIME_DATA} | {"gizmo_core/__init__.py"}
    problems += [f"wheel lacks {name}" for name in sorted(shipped - in_wheel)]
    problems += [f"sdist lacks src/{name}" for name in sorted(shipped) if f"src/{name}" not in in_sdist]
    problems += [f"sdist lacks {name}" for name in ("LICENSE", "README.md", "pyproject.toml") if name not in in_sdist]
    if not any(name.endswith(".dist-info/licenses/LICENSE") for name in in_wheel):
        problems.append("wheel lacks the LICENSE file")
    for label, names in (("wheel", in_wheel), ("sdist", in_sdist)):
        problems += [f"{label} carries {name}" for name in sorted(names) if name.startswith(NOT_SHIPPED)]
    metadata = next(name for name in in_wheel if name.endswith(".dist-info/METADATA"))
    text = zipfile.ZipFile(wheel).read(metadata).decode()
    for line in (f"Version: {number}", "Name: gizmo-core", "Requires-Python: >=3.12", "License-Expression: Apache-2.0"):
        if line not in text:
            problems.append(f"wheel metadata lacks `{line}`")
    if problems:
        raise CheckFailed("The built files are wrong:\n  " + "\n  ".join(problems))


def first_run(label, install, python, gizmo_core, home, timings):
    """Install, quickstart, then save and read one fact as an MCP client. Returns the seconds it took."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("GIT_", "XDG_", "PYTHON", "VIRTUAL_ENV", "GIZMO_", "PIPX_"))}
    env.update(HOME=str(home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIZMO_CALL_LOG="off",
               PIPX_HOME=str(home / "pipx"), PIPX_BIN_DIR=str(home / "bin"))
    home.mkdir(parents=True)
    total = 0.0
    steps = (("install", install),
             ("quickstart", lambda: run(gizmo_core(), "quickstart", "--json", env=env, cwd=home)),
             ("save and read back over MCP", None))
    report = None
    for name, action in steps:
        start = time.monotonic()
        if action is None:
            # Not from the checkout folder, so only the installed copy can be imported.
            run(python(), "-c", CLIENT, report["command"], json.dumps(report["args"]), FACT, env=env, cwd=home)
        else:
            out = action() if name != "install" else action(env)
            if name == "quickstart":
                report = json.loads(out)
                # pipx puts a link on PATH; quickstart prints the command inside the environment it links to.
                if not Path(report["command"]).is_relative_to(home.parent):
                    raise CheckFailed(f"quickstart printed {report['command']}, which is not this install")
                reported = run(report["command"], "--workspace", report["workspace"], "--version", env=env, cwd=home)
                if version() not in reported:
                    raise CheckFailed(f"The installed command reports `{reported.strip()}`, not {version()}")
        took = time.monotonic() - start
        total += took
        timings.append((label, name, took))
    timings.append((label, "total", total))
    return total


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--budget", type=float, help="Fail if the wheel path takes longer than this many seconds.")
    parser.add_argument("--pipx", action="store_true", help="Also install with pipx, as the README says to.")
    parser.add_argument("--dist", type=Path, help="Keep the built files in this folder.")
    args = parser.parse_args()
    timings = []
    try:
        with TemporaryDirectory() as temp:
            scratch = Path(temp).resolve()
            dist = (args.dist or scratch / "dist").resolve()
            dist.mkdir(parents=True, exist_ok=True)
            start = time.monotonic()
            wheel, sdist = build(dist, scratch)
            check_contents(wheel, sdist)
            timings.append(("build", "sdist and wheel, contents checked", time.monotonic() - start))
            wheel_total = None
            for label, artifact in (("wheel", wheel), ("sdist", sdist)):
                venv = scratch / label / "venv"

                def install(env, venv=venv, artifact=artifact):
                    run(sys.executable, "-m", "venv", venv)
                    run(venv / "bin" / "python", "-m", "pip", "install", "--disable-pip-version-check", artifact,
                        env=env)
                total = first_run(label, install, lambda venv=venv: venv / "bin" / "python",
                                  lambda venv=venv: venv / "bin" / "gizmo-core", scratch / label / "home", timings)
                wheel_total = total if label == "wheel" else wheel_total
            if args.pipx:
                home = scratch / "pipx" / "home"
                first_run("pipx", lambda env: run("pipx", "install", "--python", sys.executable, wheel, env=env),
                          lambda: home / "pipx" / "venvs" / "gizmo-core" / "bin" / "python",
                          lambda: home / "bin" / "gizmo-core", home, timings)
    except CheckFailed as exc:
        print(f"install check failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
    lines = ["| Path | Step | Seconds |", "| --- | --- | ---: |"]
    lines += [f"| {label} | {name} | {took:.1f} |" for label, name, took in timings]
    table = "\n".join(lines)
    print(table)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(f"### Install to first saved fact ({sys.platform}, Python {sys.version.split()[0]})\n\n"
                          f"{table}\n\nMachine time only: it leaves out reading, pasting and restarting an app.\n")
    if args.budget is not None and wheel_total > args.budget:
        print(f"install check failed: the wheel path took {wheel_total:.0f}s, over the budget of "
              f"{args.budget:.0f}s", file=sys.stderr)
        raise SystemExit(1)
    print(f"\nok: gizmo-core {version()} installs from both files and saves and reads back a fact.")


if __name__ == "__main__":
    main()
