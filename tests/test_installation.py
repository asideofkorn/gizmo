"""Verify the installed package has no dependency on a private checkout."""
from importlib.metadata import version
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import gizmo_core


class InstalledPackageTests(unittest.TestCase):
    def test_runtime_modules_are_loaded_from_installed_package(self):
        self.assertTrue(Path(gizmo_core.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()))
        for name in ("core", "gateway", "reference_context", "context_gateway",
                     "inventory", "recipes", "store", "work", "reconcile", "evolution", "evolution_identity", "evolution_worker"):
            module = gizmo_core.load(name)
            self.assertEqual(Path(module.__file__).resolve().parent, gizmo_core.RUNTIME)
        self.assertTrue((gizmo_core.RUNTIME / "BUILD.json").is_file())

    def test_generic_runner_loads_installed_runtime_without_private_checkout(self):
        repository=Path(__file__).resolve().parents[1]
        self.assertFalse((repository/'services/gizmo-core').exists())
        for filename in ('test_experiment.py','test_source_adapter.py'):
            path=repository/'evals/knowledge-evolution'/filename
            code=("import importlib.util,sys; from pathlib import Path; import gizmo_core; "
                  "path=Path(sys.argv[1]); sys.path.insert(0,str(path.parent)); "
                  "spec=importlib.util.spec_from_file_location('fixture_import',path); "
                  "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
                  "assert module.RUNTIME==gizmo_core.RUNTIME")
            with TemporaryDirectory() as directory:
                completed=subprocess.run([sys.executable,'-c',code,str(path)],cwd=directory,capture_output=True,text=True)
            self.assertEqual(completed.returncode,0,completed.stderr)
        for excluded in ('OVERNIGHT-RESULTS.md','questions.json','grading_key.json','sample.json'):
            self.assertFalse((repository/'evals/knowledge-evolution'/excluded).exists())

    def test_installed_identity_reconciliation_and_reference_workspace_coexist(self):
        core_module = gizmo_core.load("core")
        reconcile = gizmo_core.load("reconcile")
        reference = gizmo_core.load("reference_context")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            personal = root / "identity-workspace"
            personal.mkdir()
            (personal / ".gizmo-workspace").touch()
            def git(*args):
                subprocess.run(["git", "-C", str(personal), *args], check=True,
                               capture_output=True, text=True)
            git("init", "-q")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "-qm", "Synthetic seed")
            core = core_module.Core(personal, writable=True)
            def write(name, operation, **arguments):
                return getattr(core, name)(operation_id=operation,
                    expected_revision=core.discover()["revision"], **arguments)["result"]
            source = write("capture_input", "fixture-source", title="Fictional identities",
                input_type="observation", content="Two fictional records share an email.",
                coverage="full", author="Fixture", captured="2026-12-03", tags=["synthetic"],
                trust="trusted")["source_id"]
            first = write("capture_entity", "fixture-first", label="Synthetic Contact", kind="person",
                sources=[source], keys=["email:synthetic-contact@example.invalid"])["entity_id"]
            second = write("capture_entity", "fixture-second", label="S. Contact", kind="person",
                sources=[source], keys=["email:SYNTHETIC-CONTACT@example.invalid"])["entity_id"]
            self.assertNotEqual(first, second)
            report = reconcile.run(core, "rules")
            self.assertIn(sorted((first, second)), report["proposed_same"])
            self.assertEqual(len(core.resolve_entity("synthetic-contact@example.invalid")["candidates"]), 2)
            self.assertTrue(core.identity_questions()["questions"])
            result = write("confirm_identity", "fixture-confirm", basis="Synthetic user explicitly confirmed.",
                approved_by=first, approval_sources=[source],
                answers=[{"entity_id": first, "other_id": second, "answer": "same"}])
            self.assertEqual(result["answers"][0]["status"], "merged")
            old_handle = core.get_context(second, domain="entities")["matches"][0]
            self.assertEqual(old_handle["entity_id"], first)
            reference_root = root / "reference-workspace"
            reference.initialize(reference_root)
            context = reference.Context(reference_root)
            self.assertEqual(context.discover()["workspace_format"], 4)
            self.assertTrue(all(count == 0 for count in context.discover()["counts"].values()))
            self.assertEqual(len(core.resolve_entity("synthetic-contact@example.invalid")["candidates"]), 1)
            self.assertFalse((personal / "context.sqlite3").exists())
            self.assertFalse((reference_root / ".git").exists())

    def test_console_entrypoints_from_unrelated_directory(self):
        with TemporaryDirectory() as directory:
            for entry in ("gateway", "context"):
                result = subprocess.run(
                    [sys.executable, "-c", f"from gizmo_core import {entry}; {entry}()", "--help"],
                    cwd=directory, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("workspace", result.stdout)

    def test_installed_upgrade_cli_requires_write_and_handles_legacy_formats(self):
        runtime = gizmo_core.load("reference_context")
        with TemporaryDirectory() as directory:
            for old_format in (1, 2, 3):
                root = Path(directory) / str(old_format)
                runtime.initialize(root)
                self.assertEqual(runtime.Context(root).discover()["core_version"], version("gizmo-core"))
                with sqlite3.connect(root / "context.sqlite3") as db:
                    db.execute(f"PRAGMA user_version={old_format}")
                    before = db.execute("SELECT * FROM workspace").fetchall()
                command = [str(Path(sys.executable).with_name("gizmo-context")),
                           "--workspace", str(root)]
                denied = subprocess.run([*command, "upgrade"], cwd=directory,
                                        capture_output=True, text=True)
                self.assertNotEqual(denied.returncode, 0)
                with sqlite3.connect(root / "context.sqlite3") as db:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], old_format)
                upgraded = subprocess.run([*command, "--write", "upgrade"], cwd=directory,
                                          capture_output=True, text=True)
                self.assertEqual(upgraded.returncode, 0, upgraded.stderr)
                self.assertEqual(json.loads(upgraded.stdout), {
                    "workspace_format": 4, "status": "upgraded", "previous_format": old_format})
                with sqlite3.connect(root / "context.sqlite3") as db:
                    self.assertEqual(db.execute("SELECT * FROM workspace").fetchall(), before)
                repeated = subprocess.run([*command, "--write", "upgrade"], cwd=directory,
                                          capture_output=True, text=True)
                self.assertEqual(repeated.returncode, 0, repeated.stderr)
                self.assertEqual(json.loads(repeated.stdout)["status"], "already_current")


if __name__ == "__main__":
    unittest.main()
