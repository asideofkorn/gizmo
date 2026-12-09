"""Run synthetic tests against the package installed in this interpreter."""
from pathlib import Path
import sys
import unittest

import gizmo_core

root = Path(__file__).resolve().parent
# Runtime modules use the same top-level imports as installed console commands.
sys.path.insert(0, str(gizmo_core.RUNTIME))
sys.path.insert(1, str(root / "tests"))
sys.path.insert(1, str(root / "tools"))
suite = unittest.TestSuite()
for directory in (root / "tests", root / "tests/development", root / "evals/reference-first", root / "evals/archive-pilot",
                  root / "evals/ontology-evolution", root / "evals/knowledge-evolution"):
    sys.path.insert(1, str(directory))
    suite.addTests(unittest.TestLoader().discover(str(directory)))
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() else 1)
