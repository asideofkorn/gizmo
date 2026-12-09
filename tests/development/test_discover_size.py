"""discover stays small by default and gives full operation forms only where they are needed."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core import Core
import fixtures

BUDGET = 1900  # Whole JSON. Domains the request does not concern list operation names only.


class DiscoverSizeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = fixtures.synthetic_workspace(Path(temp.name) / "ws", "Discover size")
        self.core = Core(root, writable=True, can_execute=True)

    def test_generic_discover_is_compact(self):
        found = self.core.discover()
        self.assertLess(len(json.dumps(found)), BUDGET)
        for domain, names in found["registered_operations"].items():
            self.assertIsInstance(names, list, domain)
            self.assertTrue(all(isinstance(name, str) for name in names), domain)
        self.assertIn("revise_recipe", found["registered_operations"]["recipes"])
        self.assertIn("discover(domain=", found["operation_detail"])

    def test_domain_request_returns_full_forms_for_that_domain_only(self):
        found = self.core.discover(domain="recipes")
        self.assertIn("example", found["registered_operations"]["recipes"]["create_recipe"])
        self.assertIn("input_id", found["registered_operations"]["recipes"]["create_recipe"]["required"])
        self.assertIsInstance(found["registered_operations"]["inventory"], list)

    def test_task_routed_to_a_domain_gets_its_full_forms(self):
        found = self.core.discover(task="move the blue cup to shelf b")
        self.assertIn("example", found["registered_operations"]["inventory"]["move"])
        self.assertIsInstance(found["registered_operations"]["recipes"], list)


if __name__ == "__main__":
    unittest.main()
