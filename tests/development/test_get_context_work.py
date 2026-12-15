"""get_context walks the workspace history at most once per call, and not at all without observation tasks."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures
import read_session
import request_metrics
from store import Store

GIT_BUDGET = 22  # Every Git subprocess one get_context starts, including the request's ref fence.
MISSING_TASK = "task-" + "0" * 64


class GetContextWorkTests(unittest.TestCase):
    def workspace(self, raw):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Context work")
        observations = [{"id": "obs-porch", "kind": "observation", "status": "pending", "raw": raw,
                         "captured_at": "2026-11-30T09:00:00Z", "provenance": ["synthetic fixture"]}]
        (root / "personal/inventory/observations.json").write_text(
            json.dumps({"schema_version": 1, "records": observations}))
        fixtures._commit(root, "Add a synthetic observation")
        return Core(root, writable=True)

    def measure(self, core, **arguments):
        logs = []
        original = Store._git

        def git(store, *args, **kwargs):
            if args[:1] == ("log",):
                logs.append(args)
            return original(store, *args, **kwargs)

        Store._git = git
        self.addCleanup(setattr, Store, "_git", original)
        attempt = request_metrics.Attempt("get_context")
        token = request_metrics.CURRENT.set(attempt)
        try:
            with read_session.scope():
                found = core.get_context(**arguments)
        finally:
            request_metrics.CURRENT.reset(token)
            Store._git = original
        return found, logs, attempt.counts

    def test_task_lookups_walk_history_at_most_once(self):
        core = self.workspace("Pending separate task: sweep the porch.")
        task_id = core.list_tasks()["matches"][0]["task_id"]
        for arguments in ({"query": "sweep porch"}, {"query": task_id}, {"query": MISSING_TASK},
                          {"query": "porch", "domain": "tasks"}):
            found, logs, counts = self.measure(core, **arguments)
            self.assertLessEqual(len(logs), 1, arguments)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, arguments)
        found, _, _ = self.measure(core, query=task_id)
        self.assertEqual(found["matches"][0]["task_id"], task_id)
        self.assertIn("record", found["matches"][0]["evidence"])

    def test_observations_without_tasks_do_not_walk_history(self):
        core = self.workspace("The shed hinge squeaks.")
        for arguments in ({"query": "shed hinge"}, {"query": MISSING_TASK}, {"query": "hinge", "domain": "tasks"}):
            found, logs, counts = self.measure(core, **arguments)
            self.assertEqual(logs, [], arguments)
            self.assertLessEqual(counts["git_calls"], GIT_BUDGET, arguments)


if __name__ == "__main__":
    unittest.main()
