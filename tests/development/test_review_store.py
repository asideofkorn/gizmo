from pathlib import Path
import tempfile
import unittest

from store import Conflict, Store
from test_store import git, workspace


class WorkspaceAdvanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        workspace(self.root)
        git(self.root, "config", "user.name", "T")
        git(self.root, "config", "user.email", "t@example.invalid")
        self.store = Store(self.root)
        base = self.store.read()[0]
        self.first = self.store.transact("one", {}, base, lambda state, rev: {})

    def advance(self):
        (self.root / "new.json").write_text('{"new":true}')
        git(self.root, "add", "new.json")
        git(self.root, "commit", "-qm", "update seed")

    def test_divergence_blocks_reads_and_writes_until_reconciled(self):
        self.advance()
        with self.assertRaisesRegex(Conflict, "diverged"):
            self.store.read()
        with self.assertRaises(Conflict):
            self.store.transact("two", {}, self.first["revision"], lambda *args: {})
        git(self.root, "merge", "--no-ff", "-qm", "integrate core", "gizmo-core-state")
        revision, state = self.store.read()
        self.assertEqual(revision, git(self.root, "rev-parse", "HEAD"))
        self.assertEqual(state.read_json("new.json"), {"new": True})
        self.assertEqual(self.first, self.store.transact("one", {}, None, None))
        self.store.transact("two", {}, revision, lambda *args: {})
        self.assertEqual(self.first, self.store.receipt("one"))

    def test_seed_advance_mid_transaction_cannot_publish(self):
        def compute(*args):
            self.advance()
            return {}
        with self.assertRaises(Conflict):
            self.store.transact("two", {}, self.first["revision"], compute)
        self.assertEqual(self.first["revision"], git(self.root, "rev-parse", "gizmo-core-state"))
