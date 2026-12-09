"""A claim save reads the Core workspace once, however many claims its domain already holds."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from core import Core
from evolution import Evolution


def git(root, *args):
    subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True)


class ClaimReadTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name); (self.root / '.gizmo-workspace').touch()
        git(self.root, 'init', '-q'); git(self.root, 'add', '.')
        git(self.root, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'seed')
        self.core = Core(self.root, writable=True)
        lines = '\n'.join(f'Fictional title {i} is rated {i % 10}/10.' for i in range(20))
        saved = self.core.capture_input(operation_id='input', title='Fictional ratings', input_type='observation',
                                        content=lines, author='Fixture source', captured='2026-12-03', coverage='full',
                                        tags=['fixture'], expected_revision=self.core.discover()['revision'])
        self.source = lambda line: {'source_id': saved['result']['source_id'], 'revision': saved['revision'],
                                    'locator': f'line {line}'}
        self.e = Evolution(self.root, writable=True)

    def capture(self, i):
        rev = self.e.discover_evolution(include_details=False)['revision']
        return self.e.capture_claim(f'op-claim-{i}', 'fiction', f'title-{i}', 'rating', i % 10, [self.source(i + 1)], rev)

    def test_capture_reads_core_once_regardless_of_domain_size(self):
        for i in range(15):
            self.capture(i)
        calls = []
        original = self.e.core_store.read
        def counting():
            calls.append(1)
            return original()
        self.e.core_store.read = counting
        result = self.capture(15)
        self.assertEqual(result['result']['version'], 1)
        self.assertLessEqual(len(calls), 1, f'{len(calls)} Core reads for one claim save')

    def test_each_cited_input_is_fetched_once_per_save(self):
        from unittest.mock import patch
        import store
        for i in range(15):
            self.capture(i)
        calls = []
        original = store.Snapshot.source_bytes
        def counting(snapshot, path, revision):
            calls.append((path, revision))
            return original(snapshot, path, revision)
        with patch.object(store.Snapshot, 'source_bytes', counting):
            self.capture(15)
        self.assertEqual(len(calls), len(set(calls)), f'{len(calls)} fetches for {len(set(calls))} distinct inputs')

    def test_reads_outside_a_write_still_see_fresh_state(self):
        self.capture(0)
        self.assertIsNone(self.e._core_pin)
        self.assertEqual(len(self.e.query_domain('fiction')['provisional']), 1)


class WorkerSkillDateGuidanceTests(unittest.TestCase):
    def test_skill_tells_workers_when_to_use_effective_dates(self):
        import worker_skills
        text = worker_skills.get_skill()['content']
        for phrase in ('`effective_from`/`effective_to` say when a value holds',
                       'When the value is itself a date', 'observation date', 'never infer one'):
            self.assertIn(phrase, text)


if __name__ == '__main__':
    unittest.main()
