"""Inspection uses real peers but never dispatches a registered or advertised tool."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_mcp as support
from framex_agents import mcp_library
from framex_agents.mcp_discovery import inspect, project
import sys as _sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402
_sys.path.insert(0, str(_Path(__file__).resolve().parent / "helpers"))  # fake MCP servers for the tests
from mcp_http_fixture import Fixture, KEY


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"PYTHONPATH": str(support.ROOT / 'src'), 'MCP_TEST_TOKEN': KEY})
        self.env.start(); self.addCleanup(self.env.stop)

    def test_stdio_observed_and_filtered_without_grants(self):
        result = inspect(mcp_library.registration(), 'library', support.BINARY, self.root / 'run', 'read')
        self.assertEqual(result['status'], 'observed', result)
        self.assertEqual([row['state'] for row in result['tools']], ['current'])
        self.assertIn('Derived by rule', result['tools'][0]['proof'])
        raw = json.loads((self.root / 'run/exchange.json').read_text())
        self.assertFalse(raw['tool_dispatch_started'])
        self.assertNotIn('tools/call', json.dumps(raw))
        with self.assertRaises(FileExistsError):
            inspect(mcp_library.registration(), 'library', support.BINARY, self.root / 'run')

    def test_real_http_drift_and_unselected_write_never_call(self):
        for mode, state in [('sse', 'current'), ('drift', 'changed'), ('auth', None)]:
            fixture = Fixture(mode)
            try:
                result = inspect(fixture.binding(), 'internet', support.BINARY, self.root / mode)
                self.assertEqual(fixture.calls, [])
                if state:
                    self.assertEqual([row['state'] for row in result['tools']], [state, 'unregistered'])
                else:
                    self.assertEqual(result['status'], 'unavailable')
                self.assertNotIn(KEY, (self.root / mode / 'exchange.json').read_text())
            finally:
                fixture.close()

    def test_missing_tool_unsupported_metadata_and_unknown_native_input(self):
        from framex import Client
        from framex_agents.mcp_discovery import POLICY
        server = mcp_library.registration()['servers'][0]
        self.assertTrue(all(row['state'] == 'missing' for row in project(support.BINARY, server, [])['tools']))
        remote = [dict(tool, outputSchema={}) for tool in mcp_library.TOOLS]
        self.assertTrue(all(row['state'] == 'unsupported' for row in project(support.BINARY, server, remote)['tools']))
        with Client(support.BINARY) as client:
            client.load(POLICY.read_text() + '\nx[discovery#registered -> true].')
            self.assertEqual(client.query('x[discovery#state -> "current"]')['status'], 'unknown')

    def test_malformed_inventory_preserves_failed_capture(self):
        binding = support.McpTests.peer(self, "if method=='tools/list': value['tools'] += value['tools']")
        result = inspect(binding, 'library', support.BINARY, self.root / 'bad')
        self.assertEqual(result['status'], 'unavailable')
        self.assertIn('duplicate', result['reason'])
        self.assertTrue(json.loads((self.root / 'bad/exchange.json').read_text())['stdout_base64'])

    def test_scope_and_query_rejected_before_contact(self):
        for name, query in [('unknown', ''), ('library', 'x' * 129)]:
            with patch('framex_agents.mcp.Peer', side_effect=AssertionError('no contact')):
                with self.assertRaises(ValueError):
                    inspect(mcp_library.registration(), name, support.BINARY, self.root / 'none', query)
        self.assertFalse((self.root / 'none').exists())


if __name__ == '__main__':
    unittest.main()
