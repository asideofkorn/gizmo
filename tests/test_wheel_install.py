"""Build the wheel from this checkout, install it into a new virtual environment and run it from there.

This is what `pipx install git+https://github.com/asideofkorn/gizmo` does. The new environment gets only
the wheel; its dependencies (mcp, Pillow, PyJWT) are borrowed from this test environment through a .pth
path entry placed after the environment's own site-packages, so the test needs no network and a stray
copy of Gizmo can't be picked up first.
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
import tomllib
import unittest
import zipfile

REPOSITORY = Path(__file__).resolve().parents[1]
RUNTIME = REPOSITORY / "src" / "gizmo_core" / "runtime"


def run(*args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=600, **kwargs)


@unittest.skipUnless((REPOSITORY / "pyproject.toml").is_file(), "needs the source checkout to build from")
class WheelInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.root = Path(cls.temp.name).resolve()
        source = cls.root / "source"
        # Build from a clean copy of the tracked files, so local build/ or egg-info folders can't leak in.
        tracked = run("git", "-C", str(REPOSITORY), "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        if tracked.returncode == 0:
            for name in filter(None, tracked.stdout.split("\0")):
                origin = REPOSITORY / name
                if origin.is_file():
                    (source / name).parent.mkdir(parents=True, exist_ok=True)
                    (source / name).write_bytes(origin.read_bytes())
        else:
            source = REPOSITORY
        isolation = [] if importlib.util.find_spec("setuptools") is None else ["--no-build-isolation"]
        built = run(sys.executable, "-m", "pip", "wheel", "--no-deps", *isolation, "-w", str(cls.root / "dist"),
                    str(source))
        if built.returncode:
            raise AssertionError(f"Building the wheel failed:\n{built.stdout}\n{built.stderr}")
        cls.wheel = next((cls.root / "dist").glob("gizmo_core-*.whl"))
        venv = cls.root / "venv"
        made = run(sys.executable, "-m", "venv", "--without-pip", str(venv))
        if made.returncode:
            raise AssertionError(made.stderr)
        cls.python = venv / "bin" / "python"
        purelib = Path(run(str(cls.python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))")
                       .stdout.strip())
        installed = run(sys.executable, "-m", "pip", "--python", str(cls.python), "install", "--no-deps",
                        "--no-index", str(cls.wheel))
        if installed.returncode:
            raise AssertionError(installed.stdout + installed.stderr)
        (purelib / "zz_test_dependencies.pth").write_text(sysconfig.get_path("purelib") + "\n")
        cls.gizmo_core = venv / "bin" / "gizmo-core"

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_wheel_carries_every_runtime_file(self):
        names = set(zipfile.ZipFile(self.wheel).namelist())
        tracked = {path.relative_to(REPOSITORY / "src").as_posix() for path in RUNTIME.rglob("*")
                   if path.is_file() and "__pycache__" not in path.parts and not path.name.endswith(".pyc")}
        self.assertTrue({"gizmo_core/runtime/postgres_schema.sql", "gizmo_core/runtime/VERSION",
                         "gizmo_core/runtime/BUILD.json", "gizmo_core/runtime/skills/capture/SKILL.md",
                         "gizmo_core/runtime/skills/gizmo-worker/SKILL.md",
                         "gizmo_core/runtime/quickstart.py"} <= tracked)
        self.assertEqual(sorted(tracked - names), [], "runtime files missing from the wheel")

    def test_installed_wheel_runs_the_first_run_path(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "PYTHON"))}
        env.update(HOME=str(self.root / "home"), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIZMO_CALL_LOG="off")
        Path(env["HOME"]).mkdir(exist_ok=True)
        elsewhere = dict(env=env, cwd=env["HOME"])  # not the checkout, so only the installed copy can load
        version = run(str(self.gizmo_core), "--workspace", ".", "--version", **elsewhere)
        self.assertEqual(version.returncode, 0, version.stderr)
        self.assertIn(self.version(), version.stdout)
        located = run(str(self.python), "-c", "import gizmo_core; print(gizmo_core.RUNTIME)", **elsewhere)
        self.assertTrue(Path(located.stdout.strip()).is_relative_to(self.root / "venv"), located)

        workspace = self.root / "workspace"
        setup = run(str(self.gizmo_core), "quickstart", "--json", "--workspace", str(workspace), **elsewhere)
        self.assertEqual(setup.returncode, 0, setup.stderr)
        server = json.loads(setup.stdout)["mcp_servers"]["mcpServers"]["gizmo"]
        self.assertEqual(server["command"], str(self.gizmo_core))

        def call(tool, arguments):
            done = run(server["command"], *server["args"][:-1], "call", tool, json.dumps(arguments), **elsewhere)
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)
        revision = call("discover", {})["revision"]
        source_id = call("capture_input", {
            "operation_id": "op-wheel-1", "title": "Fictional plant note", "input_type": "observation",
            "content": "The fern on the fictional balcony is called Wendell.", "coverage": "full",
            "author": "Synthetic User", "captured": None, "tags": ["synthetic"],
            "expected_revision": revision})["result"]["source_id"]
        found = call("get_context", {"query": "fern Wendell"})
        self.assertIn(source_id, [match.get("source_id") for match in found["matches"]])
        skill = call("get_capture_skill", {})
        self.assertTrue(skill.get("content") or skill.get("skill"), skill)

    def version(self):
        return tomllib.loads((REPOSITORY / "pyproject.toml").read_text())["project"]["version"]

    def test_one_version_everywhere(self):
        version = self.version()
        self.assertEqual((RUNTIME / "VERSION").read_text().strip(), version)
        self.assertEqual(json.loads((RUNTIME / "BUILD.json").read_text())["version"], version)
        self.assertIn(f"gizmo_core-{version}-", self.wheel.name)
        headings = re.findall(r"^## (\S+)", (REPOSITORY / "CHANGELOG.md").read_text(), re.MULTILINE)
        self.assertIn(version, headings, "CHANGELOG.md needs a heading for the current version")


if __name__ == "__main__":
    unittest.main()
