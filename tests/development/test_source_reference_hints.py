"""An unresolved source that is almost right says what is wrong with it: a mistyped input ID or a URL without its scheme."""
from tempfile import TemporaryDirectory
import unittest

from core import Core
from fixtures import synthetic_workspace


class SourceReferenceHintTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.core = Core(synthetic_workspace(temp.name, "source-hints"), writable=True)
        saved = self.core.capture_input(operation_id='input', title='Fictional pantry note', input_type='observation',
                                        content='The fictional pantry holds three jars of plum jam.\n',
                                        author='Fixture source', captured='2026-12-03', coverage='full',
                                        tags=['fixture'], expected_revision=self.rev())
        self.input_id = saved['result']['source_id']

    def rev(self):
        return self.core.discover()['revision']

    def observe(self, op, source):
        return self.core.capture_observation(op, 'pantry', 'plum-jam', 'One jar was opened.', [source], self.rev())

    def test_truncated_input_id_says_no_such_input(self):
        with self.assertRaisesRegex(ValueError, "No input 'input-[0-9a-f]+' in this workspace.*64 hex"):
            self.observe('obs', self.input_id[:-2])
        self.assertEqual(self.observe('obs', self.input_id)['result']['sources'], [self.input_id])

    def test_url_without_scheme_names_the_full_url(self):
        for source in ('page:shop.example.org/jam/plum', 'shop.example.org/jam/plum', 'web://shop.example.org/jam/plum'):
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValueError, "web address without its scheme.*'https://shop.example.org/jam/plum'"):
                    self.observe('obs', source)
        url = 'https://shop.example.org/jam/plum'
        self.assertEqual(self.observe('obs', url)['result']['sources'], [url])

    def test_other_unknown_sources_keep_the_general_message(self):
        for source in ('no-such-source', 'notes.txt'):
            with self.subTest(source=source):
                with self.assertRaisesRegex(ValueError, 'Unresolved source reference'):
                    self.observe('obs', source)


if __name__ == '__main__':
    unittest.main()
