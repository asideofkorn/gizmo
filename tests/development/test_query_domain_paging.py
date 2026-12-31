"""query_domain tells callers its page bounds before and after they get them wrong.

The tool description never named the limit range, so an app could only learn it from a refusal,
and the refusal didn't say which argument was off (problem 9638179ac7). All data is fictional."""
import asyncio
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

import gateway


def git(root, *args):
    subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True)


class QueryDomainPagingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'ws'; self.root.mkdir()
        (self.root / '.gizmo-workspace').touch()
        git(self.root, 'init', '-q'); git(self.root, 'add', '.')
        git(self.root, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'seed')
        self.server = gateway.build_server(self.root, True, False, client_label='test')

    def test_description_states_the_page_bounds(self):
        tools = {tool.name: tool for tool in self.server._tool_manager.list_tools()}
        description = tools['query_domain'].description
        self.assertIn('limit', description)
        self.assertIn('100', description)
        self.assertIn('next_offset', description)

    def test_refusal_names_the_argument_and_value(self):
        for arguments, expected in (({'limit': 250}, 'limit 250'), ({'limit': 0}, 'limit 0'),
                                    ({'offset': -5}, 'offset -5')):
            with self.subTest(arguments=arguments):
                with self.assertRaises(Exception) as caught:
                    asyncio.run(self.server.call_tool('query_domain', {'domain': 'fiction', **arguments}))
                self.assertIn(expected, str(caught.exception))
                self.assertIn('next_offset', str(caught.exception))

    def test_largest_page_is_accepted(self):
        result = asyncio.run(self.server.call_tool('query_domain', {'domain': 'fiction', 'limit': 100}))[1]
        self.assertEqual(result['limit'], 100)


if __name__ == '__main__':
    unittest.main()
