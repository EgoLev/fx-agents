"""Pinned server schemas for stdio MCP read tools."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
from framex_agents import mcp  # noqa: E402

QUERY = {"type": "object", "additionalProperties": False, "required": ["tableId"], "properties": {
    "tableId": {"type": "string", "enum": ["requests"]},
    "fields": {"type": "array", "minItems": 1, "items": {"type": "string"}},
    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
    "filter": {"type": "array", "maxItems": 20, "items": {"type": "object", "required": ["fieldId", "op"], "additionalProperties": False,
               "properties": {"fieldId": {"type": "string"}, "op": {"enum": ["eq", "gt"]}, "value": {}}}}}}


class PinnedSchemaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.program = Path(self.temp.name) / "server"
        self.program.write_text("#!/bin/sh\n")

    def registration(self, **tool_changes):
        tool = {"name": "query_records", "description": "Query records.", "inputSchema": QUERY, "access": "read",
                "descriptor_sha256": "a" * 64} | tool_changes
        return {"version": mcp.VERSION, "servers": [{"name": "hr", "command": [str(self.program)],
                "pins": {str(self.program): "0" * 64}, "env": {"SERVICE_URL": "https://example.org/api"}, "tools": [tool]}]}

    def test_a_pinned_server_schema_with_nested_fields_is_admitted(self):
        self.assertEqual(mcp.validate(self.registration())["servers"][0]["env"], {"SERVICE_URL": "https://example.org/api"})

    def test_unpinned_nested_schemas_and_unknown_keywords_stay_refused(self):
        unpinned = self.registration()
        del unpinned["servers"][0]["tools"][0]["descriptor_sha256"]
        with self.assertRaises(ValueError):
            mcp.validate(unpinned)
        with self.assertRaises(ValueError):
            mcp.validate(self.registration(inputSchema=QUERY | {"oneOf": []}))
        with self.assertRaises(ValueError):
            mcp.validate(self.registration(access="write"))

    def test_env_holds_only_fixed_names(self):
        for env in ({"PATH": "/tmp"}, {"lower": "x"}, {"K": "a" + chr(10) + "b"}):
            registration = self.registration()
            registration["servers"][0]["env"] = env
            with self.assertRaises(ValueError):
                mcp.validate(registration)

    def test_arguments_are_checked_against_the_full_schema(self):
        ok = mcp.arguments(json.dumps({"tableId": "requests", "fields": ["start"], "limit": 5,
                                       "filter": [{"fieldId": "status", "op": "eq", "value": "Approved"}]}), QUERY)
        self.assertEqual(ok["limit"], 5)
        for bad in ({"tableId": "salaries"}, {"tableId": "requests", "limit": 500}, {"tableId": "requests", "fields": []},
                    {"tableId": "requests", "filter": [{"fieldId": "x", "op": "drop"}]}, {"tableId": "requests", "extra": 1}, {}):
            with self.assertRaises(ValueError):
                mcp.arguments(json.dumps(bad), QUERY)


class OptionalMcpTests(unittest.TestCase):
    """Optional MCP reading: without a call the task is satisfied; a call still needs a text result."""

    def test_optional_reading(self):
        policy = (HERE.parent / "src/framex_agents/policies/mcp-evidence.fx").read_text()
        binary = str(HERE.parent / ".venv/bin/framex")
        failed = [{"request": json.dumps({"tool": "_praxis_mcp"}), "reply": json.dumps({"ok": True, "output": {"status": "rejected", "text": ""}})}]
        ok = [{"request": json.dumps({"tool": "_praxis_mcp"}), "reply": json.dumps({"ok": True, "output": {"status": "ok", "text": "records"}})}]
        self.assertTrue(mcp.audit([], binary, policy, optional=True)["verified"])
        self.assertFalse(mcp.audit([], binary, policy)["verified"])
        self.assertFalse(mcp.audit(failed, binary, policy, optional=True)["verified"])
        self.assertTrue(mcp.audit(ok, binary, policy, optional=True)["verified"])


if __name__ == "__main__":
    unittest.main()
