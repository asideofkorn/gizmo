import concurrent.futures
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from store import Conflict, Store


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def workspace(root):
    git(root, "init", "-q")
    (root / ".gizmo-workspace").write_text("Local pilot\n")
    (root / "items.json").write_text('["initial"]')
    git(root, "add", ".")
    git(root, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")


class StoreTests(unittest.TestCase):
    def test_git_keeps_config_file_choice_and_drops_other_git_variables(self):
        # A sandbox points Git's global config away from the home folder; Core must not undo that.
        config = self.root / "fixture-global.gitconfig"
        config.write_text("[user]\n\tname = Fixture Global\n")
        outside = {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1", "GIT_DIR": "/nonexistent",
                   "GIT_CONFIG_PARAMETERS": "'user.name'='Injected'"}
        with mock.patch.dict(os.environ, outside):
            name = self.store._git("config", "user.name").stdout.decode().strip()
            top = self.store._git("rev-parse", "--show-toplevel").stdout.decode().strip()
        self.assertEqual(name, "Fixture Global")
        self.assertEqual(Path(top).resolve(), self.root.resolve())

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        workspace(self.root)
        self.store = Store(self.root)

    def test_atomic_files_replay_and_stale(self):
        base, _ = self.store.read()
        (self.root / "unrelated").write_text("dirty")
        git(self.root, "add", "unrelated")

        def move(state, revision):
            self.assertEqual(["initial"], state.read_json("items.json"))
            state.write_json("items.json", ["moved"])
            state["events"] = ["move"]
            return {"event": "move"}

        receipt = self.store.transact("a", {"to": "moved"}, base, move)
        fresh = Store(self.root)
        self.assertEqual(receipt, fresh.transact("a", {"to": "moved"}, base, None))
        self.assertEqual(["moved"], fresh.read()[1].read_json("items.json"))
        self.assertEqual(["move"], fresh.read()[1]["events"])
        self.assertEqual(base, git(self.root, "rev-parse", "HEAD"))
        self.assertEqual("unrelated", git(self.root, "diff", "--cached", "--name-only"))
        self.assertNotIn("unrelated", git(self.root, "ls-tree", "--name-only", receipt["revision"]))
        with self.assertRaises(Conflict):
            fresh.transact("b", {}, base, None)
        with self.assertRaises(Conflict):
            fresh.transact("a", {"to": "different"}, base, None)

    def test_partial_callback_failure_never_publishes(self):
        base, _ = self.store.read()
        def broken(state, rev):
            state.write_json("items.json", [])
            raise ValueError("invalid")
        with self.assertRaises(ValueError):
            self.store.transact("abc", {}, base, broken)
        self.assertEqual(base, self.store.read()[0])
        self.assertEqual(["initial"], self.store.read()[1].read_json("items.json"))

    def test_competing_writers(self):
        base, _ = self.store.read()
        barrier = threading.Barrier(2)
        def attempt(name):
            def apply(state, rev):
                barrier.wait(timeout=5)
                state["winner"] = name
                return {"winner": name}
            try:
                return self.store.transact(name, {}, base, apply)
            except Conflict:
                return None
        with concurrent.futures.ThreadPoolExecutor() as pool:
            results = list(pool.map(attempt, ["alice", "bob"]))
        self.assertEqual(1, sum(r is not None for r in results))

    def test_newer_storage_format_is_refused_without_writing(self):
        # A rolled-back runtime must not reinterpret or overwrite state that a
        # future, explicitly opted-in format wrote. Refs stay where they were.
        from work_store import WorkStore
        stores = (Store(self.root), WorkStore(self.root))
        for store in stores:
            store.transact("first", {}, None, lambda state, rev: {"ok": True})
        for store in stores:
            tip = git(self.root, "rev-parse", store.ref)
            future = '{"data":{},"format":2,"receipts":{}}\n'
            blob = subprocess.run(["git", "-C", str(self.root), "hash-object", "-w", "--stdin"],
                                  input=future, capture_output=True, text=True, check=True).stdout.strip()
            tree = subprocess.run(["git", "-C", str(self.root), "mktree"], capture_output=True, text=True, check=True,
                                  input=f"040000 tree {self._tree_with(store.state_path, blob)}\t.gizmo-core\n").stdout.strip()
            commit = git(self.root, "-c", "user.name=T", "-c", "user.email=t@example.invalid",
                         "commit-tree", tree, "-p", tip, "-m", "future format")
            git(self.root, "update-ref", store.ref, commit)
            with self.assertRaisesRegex(Conflict, "storage format 2"):
                store.read()
            with self.assertRaisesRegex(Conflict, "storage format 2"):
                store.transact("second", {}, None, lambda state, rev: {"ok": True})
            self.assertEqual(commit, git(self.root, "rev-parse", store.ref))

    def _tree_with(self, state_path, blob):
        name = state_path.split("/", 1)[1]
        return subprocess.run(["git", "-C", str(self.root), "mktree"], capture_output=True, text=True, check=True,
                              input=f"100644 blob {blob}\t{name}\n").stdout.strip()

    def test_scope(self):
        sub = self.root / "sub"
        sub.mkdir()
        with self.assertRaises(ValueError):
            Store(sub)
        with self.assertRaises(ValueError):
            self.store.read()[1].write_json("../other", {})
        with self.assertRaises(ValueError):
            self.store.read()[1].write_json(".gizmo-workspace", {})
        git(self.root, "rm", ".gizmo-workspace")
        git(self.root, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "remove marker")
        with self.assertRaises(ValueError):
            Store(self.root)
