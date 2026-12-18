"""find_tasks checks for inventory observations without listing the whole Git tree."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import request_metrics
from store import Store

GIT_BUDGET = 7  # State load, the observations read, and the one history search that pins a marked observation.
BLOB_BUDGET = 2  # The state document and the inventory observations.


class FindTasksWorkTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Task find work")
        # Unrelated files make a full tree listing grow with the workspace.
        for index in range(40):
            (self.root / f"notes/note-{index}.md").parent.mkdir(exist_ok=True)
            (self.root / f"notes/note-{index}.md").write_text(f"Synthetic note {index}.\n")
        fixtures._commit(self.root, "Add synthetic notes")

    def find(self, query, status=None):
        core = Core(self.root, writable=True)
        listings, logs = [], []
        original = Store._git

        def git(store, *args, **kwargs):
            if args[:2] == ("ls-tree", "-r"):
                listings.append(args)
            if args[:1] == ("log",):
                logs.append(args)
            return original(store, *args, **kwargs)

        Store._git = git
        self.addCleanup(setattr, Store, "_git", original)
        attempt = request_metrics.Attempt("find_tasks")
        token = request_metrics.CURRENT.set(attempt)
        try:
            result = core.find_tasks(query=query, status=status)
        finally:
            request_metrics.CURRENT.reset(token)
            Store._git = original
        return result, listings, logs, attempt.counts

    def test_find_without_observations_does_not_list_the_tree(self):
        result, listings, logs, counts = self.find("porch")
        self.assertEqual(result["status"], "no_match")
        self.assertEqual(listings, [])
        self.assertEqual(logs, [])
        self.assertLessEqual(counts.get("git_calls", 0), GIT_BUDGET)

    def test_find_with_a_marked_observation_does_not_list_the_tree(self):
        observations = [{"id": key, "kind": "observation", "status": "pending", "raw": raw,
                         "captured_at": "2026-11-30T09:00:00Z", "provenance": ["synthetic fixture"]}
                        for key, raw in (("obs-hinge", "The shed hinge squeaks."),
                                         ("obs-marked", "Pending separate task: sweep the porch."))]
        (self.root / "personal/inventory/observations.json").write_text(
            json.dumps({"schema_version": 1, "records": observations}))
        fixtures._commit(self.root, "Add synthetic observations")
        result, listings, logs, counts = self.find("sweep porch", status="open")
        self.assertEqual([row["source_id"] for row in result["matches"]], ["obs-marked"])
        self.assertEqual(listings, [])
        self.assertLessEqual(len(logs), 1)
        self.assertLessEqual(counts.get("git_calls", 0), GIT_BUDGET)
        self.assertLessEqual(counts.get("blob_reads", 0), BLOB_BUDGET)


if __name__ == "__main__":
    unittest.main()
