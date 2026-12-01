"""key_env: operator-named credentials passed to one network command, never shown (19 Nov 2026)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent)]
from framex_agents import command_runner, commands  # noqa: E402
from test_command_runner import SANDBOXED, spec  # noqa: E402

SECRET = "sk-FRAMEX-KEYTEST-0123456789abcdef"


def descriptor(**extra):
    return {"version": commands.VERSION, "name": "probe", "description": "Test probe.", "program": "/bin/sh",
            "argv": [], "arguments": {}, "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096, **extra}


class KeyEnvValidation(unittest.TestCase):
    def test_accepts_named_keys_with_hosts(self):
        d = commands.validate(descriptor(key_env=["DEMO_KEY"], allowed_hosts=["example.org"]))
        self.assertEqual(d["key_env"], ["DEMO_KEY"])

    def test_refuses_without_hosts_reserved_or_bad_names(self):
        for bad in ({"key_env": ["DEMO_KEY"]}, {"key_env": ["PATH"], "allowed_hosts": ["example.org"]},
                    {"key_env": ["lower"], "allowed_hosts": ["example.org"]},
                    {"key_env": ["PRAXIS_ME_TOKEN"], "allowed_hosts": ["example.org"]},
                    {"key_env": [], "allowed_hosts": ["example.org"]},
                    {"key_env": ["A", "B", "C", "D", "E"], "allowed_hosts": ["example.org"]}):
            with self.assertRaises(ValueError, msg=bad):
                commands.validate(descriptor(**bad))


class AnyHost(unittest.TestCase):
    """allowed_hosts "*" (19 Nov 2026): any public host name on 80/443; IP literals, other ports and
    non-global addresses stay refused."""
    def test_any_host_entry(self):
        from framex_agents import egress_rules
        self.assertEqual(commands.validate(descriptor(allowed_hosts=["*"]))["allowed_hosts"], ["*"])
        self.assertTrue(egress_rules.host_allowed("www.swissinfo.ch", 443, ["*"]))
        self.assertFalse(egress_rules.host_allowed("93.184.216.34", 443, ["*"]))
        self.assertFalse(egress_rules.host_allowed("example.org", 8080, ["*"]))
        self.assertTrue(egress_rules.address_blocked("10.0.0.1"))
        with self.assertRaises(ValueError):
            egress_rules.parse_entry("*foo")


@SANDBOXED
class KeyEnvRun(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve()

    def run_probe(self, script):
        argv = ["-c", script]
        handle = command_runner.launch(spec("/bin/sh", argv, key_env=["DEMO_KEY"], allowed_hosts=["example.org"]),
                                       ["/bin/sh", *argv], self.workspace)
        self.addCleanup(handle.stop)
        return handle.wait()[0]

    def test_key_reaches_the_command_and_is_redacted(self):
        os.environ["DEMO_KEY"] = SECRET
        self.addCleanup(os.environ.pop, "DEMO_KEY", None)
        receipt = self.run_probe('test -n "$DEMO_KEY" && echo has-key; echo "$DEMO_KEY"; echo "$OPENROUTER_API_KEY"')
        self.assertIn("has-key", receipt["stdout"])
        self.assertNotIn(SECRET, receipt["stdout"] + receipt["stderr"])

    def test_missing_key_refuses_before_start(self):
        os.environ.pop("DEMO_KEY", None)
        with self.assertRaises(command_runner.Refused):
            self.run_probe("echo started")


if __name__ == "__main__":
    unittest.main()
