"""One tool call shares one Git helper process for its ref, tree and file reads. These tests bound the processes a
call starts, and check that the helper ends with the call, never changes an answer and never hides a changed ref."""
import concurrent.futures
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest import mock

from core import Core
from evolution import Evolution, EvolutionStore
import fixtures
import read_session
import request_metrics
import store as store_module
from store import Conflict, Store
from work_store import WorkStore

SHED = {"predicates": {"hook": {"value_type": "string", "cardinality": "one", "temporal": False}}}
READS = {  # Git processes each read may start: the helper, and a history walk where publications are named.
    "discover": ({}, 1), "list_tasks": ({}, 1), "find_input_captures": ({"source_url": "https://example.invalid/a"}, 1),
    "get_context": ({"query": "lantern bracket"}, 2)}
WRITE_BUDGET = 13  # The helper, one ancestry check, and the Git calls that build and publish the commit.


def git(root, *args, data=None):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
                          input=data, check=True, capture_output=True, text=True).stdout.strip()


class Processes:
    """Every Git process started while active."""

    def __enter__(self):
        self.started = started = []
        original = subprocess.Popen

        class Counted(original):
            def __init__(self, args, *rest, **kwargs):
                super().__init__(args, *rest, **kwargs)
                if args[0] == "git":
                    started.append(self)

        self.patch = mock.patch.object(subprocess, "Popen", Counted)
        self.patch.start()
        return self

    def __exit__(self, *_):
        self.patch.stop()

    def helpers(self):
        return [p for p in self.started if p.args[-2:] == ["cat-file", "--batch"]]


class GitHelperTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.root = fixtures.synthetic_workspace(self.folder / "ws", "Helper work").resolve()
        self.core = Core(self.root, writable=True)

    def save(self, n, core=None):
        core = core or self.core
        return core.capture_input(operation_id=f"note-{n}", title=f"Garden note {n}", input_type="observation",
                                  content=f"Lantern bracket {n} needs oil.", author="Fixture author",
                                  captured="2026-11-30", coverage="full", tags=["fixture"],
                                  expected_revision=core.store.read()[0])

    def call(self, name, **arguments):
        with read_session.scope():
            return getattr(self.core, name)(**arguments)

    def test_each_read_starts_a_bounded_number_of_git_processes(self):
        evolution = Evolution(self.root, writable=True, can_execute=True)
        evolution.bootstrap_domain("boot", "garden", SHED, "Reviewed fictional contract",
                                   evolution.discover_evolution()["revision"])
        for count in (1, 6):
            for n in range(count):
                self.save(f"{count}-{n}")
            self.core.list_tasks()  # The first read after a publication also checks that it descends from HEAD.
            for name, (arguments, most) in READS.items():
                attempt = request_metrics.Attempt(name)
                token = request_metrics.CURRENT.set(attempt)
                try:
                    with Processes() as seen:
                        self.call(name, **arguments)
                finally:
                    request_metrics.CURRENT.reset(token)
                self.assertLessEqual(len(seen.started), most, name)
                self.assertEqual(attempt.counts["git_calls"], len(seen.started), name)
                self.assertTrue(all(p.returncode is not None for p in seen.started), name)

    def test_a_write_shares_one_helper_and_ends_it(self):
        self.save("first")
        base = self.core.store.read()[0]
        with Processes() as seen:
            self.core.capture_input(operation_id="counted", title="Counted", input_type="observation", content="Oil it.",
                                    author="Fixture author", captured="2026-11-30", coverage="full", tags=["fixture"],
                                    expected_revision=base)
        self.assertLessEqual(len(seen.started), WRITE_BUDGET, [p.args[3:6] for p in seen.started])
        self.assertTrue(all(p.returncode is not None for p in seen.started))

    def test_no_helper_outlives_its_call_even_when_the_call_fails(self):
        with Processes() as seen:
            with self.assertRaises(RuntimeError), read_session.scope():
                self.core.store.read()
                self.assertIsNone(seen.helpers()[0].poll())
                raise RuntimeError("fixture failure")
        self.assertEqual(len(seen.helpers()), 1)
        self.assertIsNotNone(seen.helpers()[0].returncode)
        self.assertIsNone(read_session.HELPERS.get())

    def test_a_helper_ends_when_its_process_is_killed(self):
        code = ("import sys,time,read_session\nfrom store import Store\n"
                "with read_session.scope():\n"
                " s=Store(sys.argv[1]); s.read(); print(s._reader().process.pid,flush=True); time.sleep(60)\n")
        env = {**os.environ, "PYTHONPATH": str(Path(store_module.__file__).parent)}
        with subprocess.Popen([sys.executable, "-c", code, str(self.root)], stdout=subprocess.PIPE, env=env) as owner:
            helper = int(owner.stdout.readline())
            owner.send_signal(signal.SIGKILL)
        for _ in range(200):
            try:
                os.kill(helper, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail("The helper outlived its owner.")

    def test_a_helper_that_fails_mid_call_changes_no_answer(self):
        for n in range(3):
            self.save(n)
        original = store_module._ObjectReader.read_all
        self.addCleanup(setattr, store_module._ObjectReader, "PATIENCE", store_module._ObjectReader.PATIENCE)
        store_module._ObjectReader.PATIENCE = 0.5
        for how in ("killed", "garbled", "hung"):
            for name, (arguments, _) in READS.items():
                expected, seen = self.call(name, **arguments), [0]
                total = [0]

                def counting(reader, asked):
                    total[0] += 1
                    return original(reader, asked)

                with mock.patch.object(store_module._ObjectReader, "read_all", counting):
                    self.call(name, **arguments)
                for at in {1, 2, total[0] // 2, total[0] - 1, total[0]}:
                    seen[0] = 0

                    def failing(reader, asked):
                        seen[0] += 1
                        if seen[0] == at and how == "killed":
                            reader.process.kill()
                            reader.process.wait()
                        elif seen[0] == at and how == "garbled":
                            reader.unread += b"not a header at all\n"
                        elif seen[0] == at:
                            reader.process.send_signal(signal.SIGSTOP)
                        return original(reader, asked)

                    with mock.patch.object(store_module._ObjectReader, "read_all", failing):
                        self.assertEqual(self.call(name, **arguments), expected, (how, name, at))

    def test_a_helper_that_cannot_start_changes_no_answer(self):
        self.save("first")
        expected = {name: self.call(name, **arguments) for name, (arguments, _) in READS.items()}
        original = subprocess.Popen

        class Refusing(original):
            def __init__(self, args, *rest, **kwargs):
                if args[-2:] == ["cat-file", "--batch"] and kwargs["stderr"] == subprocess.DEVNULL:
                    raise BlockingIOError("fixture: no process to spare")
                super().__init__(args, *rest, **kwargs)

        with mock.patch.object(subprocess, "Popen", Refusing):
            for name, (arguments, _) in READS.items():
                self.assertEqual(self.call(name, **arguments), expected[name], name)
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):  # No git at all is an error, never an empty workspace.
            with self.assertRaises(OSError), read_session.scope():
                self.core.store.read()

    def test_a_state_file_the_helper_misses_is_confirmed_before_it_reads_as_empty(self):
        self.save("first")
        original = store_module._ObjectReader.read_all

        def forgetful(reader, asked):
            return [(None, None, None) if name.endswith("state.json") else answer
                    for name, answer in zip(asked, original(reader, asked))]

        with mock.patch.object(store_module._ObjectReader, "read_all", forgetful):
            self.save("second")
        self.assertEqual(len(self.core.store.read()[1]["inputs"]), 2)

    def test_failed_calls_leak_no_process_or_file_handle(self):
        self.save("first")
        self.call("discover")
        handles = len(os.listdir("/dev/fd"))
        with Processes() as seen:
            for how in range(12):
                with self.assertRaises(RuntimeError), read_session.scope():
                    self.core.store.read()
                    if how % 3 == 1:
                        self.core.store._reader().process.kill()
                    if how % 3 == 2:
                        self.core.store._reader().process.send_signal(signal.SIGSTOP)
                        self.core.store._reader().broken = True
                    raise RuntimeError("fixture failure")
        self.assertEqual(len(seen.helpers()), 12)
        self.assertTrue(all(p.returncode is not None for p in seen.started))
        self.assertEqual(len(os.listdir("/dev/fd")), handles)

    def test_a_forked_process_does_not_share_the_helper(self):
        self.save("first")
        with read_session.helpers():
            revision, _ = self.core.store.read()
            child = os.fork()
            if child == 0:
                code = 1
                try:
                    shared = self.core.store._reader()
                    same = self.core.store.read()[0] == revision
                    read_session.HELPERS.get().close()
                    code = 0 if shared is None and same else 2
                finally:
                    os._exit(code)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 0)
            self.assertEqual(self.core.store.read()[0], revision)
            self.assertIsNotNone(self.core.store._reader())  # The child's close left the parent's helper alone.

    def test_a_write_that_loses_a_race_is_refused(self):
        self.save("first")
        other = Store(self.root)

        def apply(state, revision):
            other.transact("winner", {}, revision, lambda *_: {"ok": True})
            return {"ok": False}

        with self.assertRaises(Conflict):
            self.core.store.transact("loser", {}, None, apply)
        receipts = self.core.store._load()[3]
        self.assertIn("winner", receipts)
        self.assertNotIn("loser", receipts)

    def test_gc_and_pack_refs_between_and_during_reads(self):
        for n in range(3):
            self.save(n)
        expected = self.call("get_context", query="lantern bracket")
        with read_session.scope():
            self.core.store.read()  # The helper is open on loose objects and loose refs now.
            git(self.root, "pack-refs", "--all")
            git(self.root, "gc", "--prune=now", "-q")
            self.assertEqual(self.core.get_context(query="lantern bracket"), expected)
        self.save("packed")
        with read_session.scope():
            self.core.store.read()  # Now on a pack, which the next gc replaces.
            git(self.root, "gc", "--prune=now", "-q")
            self.assertEqual(len(self.core.get_context(query="lantern bracket", domain="inputs")["matches"]), 4)

    def test_every_call_sees_another_writer(self):
        other = Core(self.root, writable=True)
        for n in range(3):
            self.save(n, core=other)
            if n == 1:
                git(self.root, "pack-refs", "--all")
            found = self.call("get_context", query=f"lantern bracket {n}", domain="inputs")
            self.assertEqual(found["revision"], git(self.root, "rev-parse", Store.ref))
            self.assertIn(f"Garden note {n}", [row["title"] for row in found["matches"]])

    def test_the_read_fence_covers_every_ref_a_read_uses(self):
        self.save("first")
        tip = git(self.root, "rev-parse", "HEAD")
        moved = git(self.root, "commit-tree", tip + "^{tree}", "-p", tip, "-m", "moved")
        for ref in (Store.ref, EvolutionStore.ref, WorkStore.ref, "HEAD"):
            for start in ("absent", "loose", "packed"):
                if start == "absent" and ref in (Store.ref, "HEAD"):
                    continue
                before = subprocess.run(["git", "-C", str(self.root), "rev-parse", "-q", "--verify", ref],
                                        capture_output=True, text=True).stdout.strip()
                if start != "absent" and not before:
                    git(self.root, "update-ref", ref, tip)
                if start == "packed":
                    git(self.root, "pack-refs", "--all")
                with self.subTest(ref=ref, start=start):
                    with self.assertRaisesRegex(Conflict, "refs changed during read"), read_session.scope():
                        self.core.store.read()
                        git(self.root, "update-ref", ref, moved)
                    with self.assertRaisesRegex(Conflict, "refs changed during read"), read_session.scope():
                        read_session.CURRENT.get().guard(self.core.store)
                        self.core.store._reader().process.kill()  # The second look then uses Git itself.
                        git(self.root, "update-ref", ref, tip)
                if before:
                    git(self.root, "update-ref", ref, before)
                else:
                    git(self.root, "update-ref", "-d", ref)
        with read_session.scope():  # A helper that dies is not a changed ref.
            self.core.store.read()
            self.core.store._reader().process.kill()
        with read_session.scope():  # No read consults any other ref, so moving one fails nothing.
            self.core.store.read()
            git(self.root, "tag", "unrelated")

    def test_purged_content_is_out_of_reach_afterwards(self):
        saved = self.save("secret")
        source = saved["result"]["source_id"]
        blob = git(self.root, "rev-parse", f"{saved['revision']}:{saved['result']['path']}")
        git(self.root, "gc", "-q")
        self.core.withdraw_input("withdraw", source, "Fixture withdrawal", self.core.store.read()[0])
        with read_session.helpers():
            self.assertEqual(self.core.store._object(blob)[0], b"blob")
            with Processes() as seen:
                self.assertTrue(self.core.store.purge_withdrawn()["verified_absent"])
            self.assertEqual(seen.helpers(), [])
        with read_session.helpers():
            self.assertIsNone(self.core.store._object(blob)[0])
            self.assertIsNone(self.core.store._object(saved["revision"])[0])

    def test_publications_match_the_full_check(self):
        for n in range(4):
            self.save(n)
        source = self.core.store.read()[1]["inputs"]
        self.core.withdraw_input("withdraw", next(iter(source)), "Fixture withdrawal", self.core.store.read()[0])
        # A seed commit merges the Core history, and an unchanged-state commit sits on another publication.
        git(self.root, "merge", "-q", "--no-ff", "-m", "merge", Store.ref)
        self.save("after-merge")
        store = self.core.store
        tip, _, _, receipts = store._load()
        parent = receipts["note-3"]["parent"]
        twin = git(self.root, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", "sibling")
        joined = git(self.root, "commit-tree", f"{tip}^{{tree}}", "-p", tip, "-p", twin, "-m", "join")
        git(self.root, "update-ref", Store.ref, joined)
        tip, _, _, receipts = store._load()
        full = {key: store._receipt(key, record, tip, receipts) for key, record in receipts.items()}
        with read_session.scope():
            quick = store._publications(receipts, tip)
            self.assertEqual(store.receipts(receipts), full)
            self.assertEqual({key: store.receipt(key) for key in receipts}, full)
        self.assertEqual(quick, {key: full[key] for key in quick})
        withdrawn = {key for key, record in receipts.items() if record.get("withdrawn_by")}
        self.assertEqual(set(receipts) - set(quick), withdrawn | {"note-3"})  # note-3's parent has two children

    def test_a_missing_publication_is_still_refused(self):
        self.save("first")
        store = self.core.store
        tip, _, _, receipts = store._load()
        parent = receipts["note-first"]["parent"]
        # The state is grafted onto the parent as a merge, so no commit in the history published it.
        other = git(self.root, "commit-tree", f"{parent}^{{tree}}", "-m", "root")
        lost = git(self.root, "commit-tree", f"{tip}^{{tree}}", "-p", parent, "-p", other, "-m", "graft")
        git(self.root, "update-ref", Store.ref, lost)
        with self.assertRaisesRegex(Conflict, "publication is missing"), read_session.scope():
            store.receipt("note-first")

    def test_a_linked_worktree_and_a_checked_out_core_ref_are_still_judged_by_git(self):
        self.save("first")
        linked = self.folder / "linked"
        git(self.root, "worktree", "add", "-q", "-b", "side", str(linked))
        self.assertFalse(Store(linked)._plainly_not_checked_out())  # .git is a file there
        self.assertTrue(self.core.store._plainly_not_checked_out())
        with read_session.scope():
            self.assertEqual(Store(linked).read()[0], self.core.store.read()[0])
        git(linked, "checkout", "-q", Store.ref.removeprefix("refs/heads/"))
        with self.assertRaisesRegex(ValueError, "checked-out"), read_session.scope():
            self.core.store.read()
        git(linked, "checkout", "-q", "side")
        git(self.root, "symbolic-ref", "refs/heads/alias", Store.ref)
        git(linked, "symbolic-ref", "HEAD", "refs/heads/alias")
        with self.assertRaisesRegex(ValueError, "checked-out"), read_session.scope():
            self.core.store.read()

    def test_a_removed_marker_and_a_subfolder_are_still_refused(self):
        with self.assertRaises(ValueError), read_session.scope():
            self.core.store.read()
            Store(self.root / "personal")
        git(self.root, "rm", "-q", "--cached", ".gizmo-workspace")
        git(self.root, "commit", "-qm", "remove marker")
        with self.assertRaisesRegex(ValueError, "marker"), read_session.scope():
            self.core.store.read()

    def test_the_helper_ignores_outside_git_variables(self):
        self.save("first")
        expected = self.call("get_context", query="lantern bracket")
        with mock.patch.dict(os.environ, {"GIT_DIR": "/nonexistent", "GIT_OBJECT_DIRECTORY": "/nonexistent"}):
            with Processes() as seen:
                self.assertEqual(self.call("get_context", query="lantern bracket"), expected)
        self.assertEqual(len(seen.started), 2)

    def test_threads_of_one_call_share_the_helper(self):
        state = self.core.store.read()[1]
        names = [f"{state._revision}:{path}" for path in state.paths()] * 5
        with read_session.helpers():
            store = self.core.store
            expected = [store._object(name) for name in names]
            reader = store._reader()
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                self.assertEqual(list(pool.map(reader.read, names)), expected)

    def test_tree_listings_match_git_for_unusual_names_and_sha256(self):
        root = self.folder / "other"
        root.mkdir()
        git(root, "init", "-q", "--object-format=sha256")
        for name in (".gizmo-workspace", "a b/c d.txt", "a b/é.txt", "a b/line\nbreak", "deep/er/file", "deep.txt"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(json.dumps(name))
        git(root, "add", ".")
        git(root, "commit", "-qm", "seed")
        store = Store(root)
        state = store.read()[1]
        plain, reads = state.paths(), {path: state.read_bytes(path) for path in state.paths()}
        with read_session.scope():
            state = store.read()[1]
            self.assertEqual(state.paths(), plain)
            state.prefetch(plain)
            self.assertEqual({path: state.read_bytes(path) for path in plain}, reads)
            self.assertFalse(store.read()[1].exists("deep/missing"))
            self.assertTrue(store.read()[1].exists("deep/er/file"))

    def test_large_batches_answer_in_order(self):
        # More and larger files than the pipes hold, so asking ahead must not stall or mix answers up.
        base, _ = self.core.store.read()
        files = {f"bulk/{n:03}.txt": (b"%d " % n) * (40_000 if n % 40 == 0 else n) for n in range(170)}
        entries = "".join(f"100644 blob {git(self.root, 'hash-object', '-w', '--stdin', data=body.decode())}\t{path[5:]}\n"
                          for path, body in files.items())
        tree = git(self.root, "mktree", data=entries)
        commit = git(self.root, "commit-tree", git(self.root, "mktree", data=f"040000 tree {tree}\tbulk\n"), "-p", base,
                     "-m", "bulk")
        with read_session.helpers():
            names = [(commit, path) for path in [*files, "bulk/missing", "bulk", "none/x"]]
            self.assertEqual(self.core.store._batch(names), {(commit, path): body for path, body in files.items()})


if __name__ == "__main__":
    unittest.main()
