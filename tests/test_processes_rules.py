"""Descriptor fields for background processes and network, and host matching rules."""
import copy
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import commands, egress_rules

BASE = {"version": commands.VERSION, "name": "serve", "description": "Serve a directory.",
        "program": "/bin/cp", "argv": ["{input}"],
        "arguments": {"input": {"kind": "path", "suffix": [".md"], "exists": True}},
        "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}


def make(**changes):
    return commands.validate(copy.deepcopy(BASE) | changes)


class DescriptorFields(unittest.TestCase):
    def test_new_fields_validate(self):
        got = make(background=True, max_seconds=1800, listen_ports=[8000],
                   allowed_hosts=["pypi.org", "*.pythonhosted.org"])
        self.assertEqual(got["max_seconds"], 1800)
        self.assertEqual(got["listen_ports"], [8000])
        for bad in ({"listen_ports": [80]}, {"listen_ports": [70000]},
                    {"listen_ports": list(range(8000, 8009))}, {"listen_ports": []},
                    {"background": True, "max_seconds": 0}, {"background": True, "max_seconds": 3601},
                    {"max_seconds": 600}, {"allowed_hosts": []},
                    {"allowed_hosts": ["h%d.org" % i for i in range(17)]},
                    {"allowed_hosts": ["bad host"]}, {"background": "yes"}, {"surprise": 1}):
            with self.assertRaises(ValueError, msg=str(bad)):
                make(**bad)

    def test_connect_ports_validate(self):
        self.assertEqual(make(connect_ports=[8765])["connect_ports"], [8765])
        for bad in ({"connect_ports": [80]}, {"connect_ports": [70000]}, {"connect_ports": []},
                    {"connect_ports": list(range(8000, 8009))}, {"connect_ports": [8765, 8765]},
                    {"connect_ports": "8765"}, {"connect_ports": [True]}):
            with self.assertRaises(ValueError, msg=str(bad)):
                make(**bad)

    def test_connect_only_to_own_declared_ports(self):
        """Ruling 10: a command reaches only ports in its own listen_ports or connect_ports."""
        server = make(name="server", background=True, listen_ports=[8765])
        client = make(name="client", connect_ports=[8765])
        plain = make(name="plain")
        binding = {"commands": {name: {"descriptor": value} for name, value in
                                (("server", server), ("client", client), ("plain", plain))}}
        self.assertEqual(commands.network_request(binding, plain), ([], [], []))
        self.assertEqual(commands.network_request(binding, client), ([], [], [8765]))
        self.assertEqual(commands.network_request(binding, server), ([], [8765], [8765]))
        both = make(name="both", listen_ports=[9000], connect_ports=[8765, 9000])
        self.assertEqual(commands.network_request(binding, both), ([], [9000], [8765, 9000]))

    def test_old_descriptor_unchanged(self):
        # The eight examples that predate the new fields; server, api-test and pip-install use them on purpose.
        old = {"test-python", "test-framex", "pdf", "docx", "xlsx", "git-status", "git-diff", "git-checkpoint"}
        found = {path.stem for path in (ROOT / "examples" / "commands").glob("*.json")}
        self.assertLessEqual(old, found, "every named older example must exist, or the filter checks nothing")
        for path in sorted((ROOT / "examples" / "commands").glob("*.json")):
            if path.stem not in old:
                continue
            raw = json.loads(path.read_text())
            self.assertEqual(commands.validate(raw), json.loads(commands.encode(raw)), path.name)
            self.assertFalse({"background", "max_seconds", "listen_ports", "connect_ports", "allowed_hosts"}
                             & set(commands.validate(raw)))


class Hardening(unittest.TestCase):
    def test_more_blocked_addresses(self):
        for blocked in ("100.64.0.1", "100.100.100.200", "::7f00:1", "64:ff9b::7f00:1", "2002:7f00:1::",
                        "::ffff:10.0.0.1", "64:ff9b::a00:1", "2002:a00:1::", "192.0.0.1", "240.0.0.1"):
            self.assertTrue(egress_rules.address_blocked(blocked), blocked)

    def test_hostile_characters(self):
        for host in ("a@x.evil.com", "a/b.evil.com", "a?b.evil.com", "a#b.evil.com", "a\\b.evil.com",
                     "a:b.evil.com", "a%b.evil.com", "[x].evil.com", " x.evil.com", "x.evil.com ",
                     "x y.evil.com", "-x.evil.com", "x-.evil.com", "x_y.evil.com"):
            self.assertFalse(egress_rules.host_allowed(host, 443, ["*.evil.com"]), repr(host))
            with self.assertRaises(ValueError, msg=repr(host)):
                egress_rules.normalize_host(host)
        for entry in ("a@x.evil.com", "*.a/b.com", " pypi.org"):
            with self.assertRaises(ValueError, msg=entry):
                make(allowed_hosts=[entry])

    def test_noncanonical_ipv4(self):
        for host in ("0177.0.0.1", "2130706433", "0x7f.1", "0x7f000001", "127.1", "１２７.0.0.1"):
            self.assertFalse(egress_rules.host_allowed(host, 443, ["127.0.0.1", "0177.0.0.1", "*.example.org"]), host)
            with self.assertRaises(ValueError, msg=host):
                egress_rules.normalize_host(host)
        for entry in ("*.0.0.1", "*.1", "*.org", "*.com", "0177.0.0.1", "2130706433", "*.1.2.3.4"):
            with self.assertRaises(ValueError, msg=entry):
                make(allowed_hosts=[entry])
        self.assertEqual(make(allowed_hosts=["*.example.org"])["allowed_hosts"], ["*.example.org"])

    def test_normalized_host_contract(self):
        self.assertEqual(egress_rules.normalize_host("Files.PyPI.org."), "files.pypi.org")
        self.assertEqual(egress_rules.normalize_host("a\u3002example.org"), "a.example.org")
        self.assertEqual(egress_rules.normalize_host("::1"), "::1")
        self.assertEqual(egress_rules.normalize_host("Stra\u00dfe.example"), "strasse.example")

    def test_descriptor_normalizes_and_rejects_duplicates(self):
        got = make(allowed_hosts=["PyPI.org.", "*.PythonHosted.ORG:8443", "[2606:4700::1111]:443", "B\u00fccher.example"])
        self.assertEqual(got["allowed_hosts"], ["pypi.org", "*.pythonhosted.org:8443", "[2606:4700::1111]:443",
                                                "xn--bcher-kva.example"])
        self.assertEqual(got, make(allowed_hosts=got["allowed_hosts"]))
        with self.assertRaises(ValueError):
            make(allowed_hosts=["pypi.org", "PyPI.org."])
        with self.assertRaises(ValueError):
            make(listen_ports=[8000, 8000])


class HostMatching(unittest.TestCase):
    def test_wildcard_matches_whole_labels(self):
        rules = ["*.pythonhosted.org"]
        self.assertTrue(egress_rules.host_allowed("files.pythonhosted.org", 443, rules))
        self.assertTrue(egress_rules.host_allowed("A.B.PythonHosted.org.", 443, rules))
        self.assertFalse(egress_rules.host_allowed("evilpythonhosted.org", 443, rules))
        self.assertFalse(egress_rules.host_allowed("pythonhosted.org", 443, rules))

    def test_ports_default_80_443(self):
        self.assertTrue(egress_rules.host_allowed("pypi.org", 443, ["pypi.org"]))
        self.assertTrue(egress_rules.host_allowed("PyPI.org", 80, ["pypi.org"]))
        self.assertFalse(egress_rules.host_allowed("pypi.org", 22, ["pypi.org"]))
        self.assertTrue(egress_rules.host_allowed("pypi.org", 8443, ["pypi.org:8443"]))
        self.assertFalse(egress_rules.host_allowed("pypi.org", 443, ["pypi.org:8443"]))

    def test_ip_literal_only_when_listed(self):
        self.assertFalse(egress_rules.host_allowed("151.101.0.223", 443, ["pypi.org", "*.example.org"]))
        self.assertTrue(egress_rules.host_allowed("151.101.0.223", 443, ["151.101.0.223"]))
        self.assertFalse(egress_rules.host_allowed("151.101.0.224", 443, ["151.101.0.223"]))

    def test_idna(self):
        self.assertTrue(egress_rules.host_allowed("bücher.example", 443, ["xn--bcher-kva.example"]))
        self.assertTrue(egress_rules.host_allowed("xn--bcher-kva.example", 443, ["bücher.example"]))

    def test_blocked_addresses(self):
        for blocked in ("10.0.0.1", "127.0.0.1", "169.254.1.1", "::1", "fe80::1", "0.0.0.0", "224.0.0.1",
                        "::ffff:127.0.0.1", "192.168.1.1", "172.16.0.1", "::", "ff02::1", "fc00::1"):
            self.assertTrue(egress_rules.address_blocked(blocked), blocked)
        self.assertFalse(egress_rules.address_blocked("151.101.0.223"))
        self.assertFalse(egress_rules.address_blocked("2606:4700::1111"))
        self.assertTrue(egress_rules.address_blocked("not an address"))


if __name__ == "__main__":
    unittest.main()
