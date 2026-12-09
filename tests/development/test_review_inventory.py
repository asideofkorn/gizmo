from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import inventory_domain as domain
from test_inventory_domain import Files, correct_args, move_args, seed_inventory


class UnknownItemTests(unittest.TestCase):
    def test_missing_item_has_actionable_error_and_never_mutates(self):
        with TemporaryDirectory() as directory:
            seed_inventory(Path(directory))
            state = Files(Path(directory))
        original = state.files.copy()
        for operation, args in (("move", move_args()), ("correct", correct_args())):
            for method in (domain.preview, domain.apply_operation):
                with self.subTest(operation=operation, method=method.__name__):
                    with self.assertRaisesRegex(ValueError, "Unknown inventory item.*item_id"):
                        method(state, "r1", operation, {**args, "item_id": "missing"})
                    self.assertEqual(state.files, original)
