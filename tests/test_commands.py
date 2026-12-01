"""Command descriptors: validation, versioned registry, bound argument expansion."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import commands
from framex_agents.runtime import database

BASE = {"version": commands.VERSION, "name": "copy", "description": "Copy a Markdown file.",
        "program": "/bin/cp", "argv": ["{input}", "{output}"],
        "arguments": {"input": {"kind": "path", "suffix": [".md"], "exists": True},
                      "output": {"kind": "path", "suffix": [".md", ".txt"], "exists": False}},
        "runs_workspace_code": False, "timeout_seconds": 10, "output_bytes": 4096}


def make(**changes):
    return commands.validate(copy.deepcopy(BASE) | changes)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "files"
        self.workspace.mkdir()
        (self.workspace / "notes.md").write_text("x")

    def expand(self, spec, **values):
        return commands.expand(spec, self.workspace, json.dumps(values))

    def test_validate_rejects_relative_program(self):
        with self.assertRaisesRegex(ValueError, "program"):
            make(program="bin/cp")

    def test_validate_rejects_unknown_placeholder(self):
        with self.assertRaisesRegex(ValueError, "x"):
            make(argv=["{input}", "{x}"])

    def test_validate_bounds(self):
        for change in ({"timeout_seconds": 0}, {"timeout_seconds": 601}, {"output_bytes": 65537}, {"extra_read": ["rel"]}):
            with self.assertRaises(ValueError):
                make(**change)

    def test_register_pins_program_hash_and_versions(self):
        db = database(self.root / "state.sqlite")
        path = self.root / "copy.json"
        path.write_text(json.dumps(BASE))
        first, second = commands.register(db, path), commands.register(db, path)
        self.assertEqual((first["version"], second["version"]), (1, 2))
        self.assertEqual(first["program_sha256"], hashlib.sha256(Path("/bin/cp").read_bytes()).hexdigest())
        bound = commands.bind(db, ["copy"])
        self.assertEqual(bound["version"], commands.VERSION)
        self.assertEqual(bound["commands"]["copy"]["sha256"], second["sha256"])
        self.assertEqual([c["name"] for c in commands.inventory(db)], ["copy"])
        with self.assertRaises(ValueError):
            commands.bind(db, ["missing"])

    def test_expand_path_rules(self):
        spec = make()
        for bad in ("../x.md", "/etc/passwd", "notes.pdf"):
            with self.assertRaises(ValueError, msg=bad):
                self.expand(spec, input=bad, output="out.md")
        with self.assertRaises(ValueError):
            self.expand(spec, input="missing.md", output="out.md")
        with self.assertRaises(ValueError):
            self.expand(spec, input="notes.md", output="notes.md")
        self.assertEqual(self.expand(spec, input="notes.md", output="out.md"), ["/bin/cp", "./notes.md", "./out.md"])

    def test_path_argument_may_name_the_workspace_root(self):
        # Final review M6: the test-python example takes a file or folder; "." names the whole workspace.
        example = json.loads((ROOT / "examples/commands/test-python.json").read_text())
        spec = commands.validate(example)
        self.assertEqual(self.expand(spec, target=".")[-1], ".")
        self.assertEqual(self.expand(spec, target="notes.md")[-1], "./notes.md")
        (self.workspace / "sub").mkdir()
        for bad in ("..", "./", "sub/..", "/", "../files"):
            with self.assertRaises(ValueError, msg=bad):
                self.expand(spec, target=bad)
        with self.assertRaises(ValueError):
            self.expand(make(), input=".", output="o.md")  # a suffix rule never matches "."
        absent = commands.validate(dict(example, arguments={"target": {"kind": "path", "exists": False}}))
        with self.assertRaisesRegex(ValueError, "not exist yet"):
            self.expand(absent, target=".")

    def test_expand_enum_and_pattern(self):
        spec = make(argv=["{mode}", "{tag}"], arguments={"mode": {"kind": "enum", "values": ["a", "b"]},
                                                         "tag": {"kind": "pattern", "pattern": "[a-z]{1,3}"}})
        self.assertEqual(self.expand(spec, mode="a", tag="abc"), ["/bin/cp", "a", "abc"])
        for values in ({"mode": "c", "tag": "a"}, {"mode": "a", "tag": "abcd"}, {"mode": "a", "tag": "ab\n"}):
            with self.assertRaises(ValueError):
                self.expand(spec, **values)
        with self.assertRaises(ValueError):
            make(argv=["{tag}"], arguments={"tag": {"kind": "pattern", "pattern": "a" * 201}})

    def test_expand_rejects_extra_or_missing_keys_and_non_strings(self):
        spec = make()
        for values in ({"input": "notes.md"}, {"input": "notes.md", "output": "o.md", "z": "1"},
                       {"input": 1, "output": "o.md"}, {"input": "notes.md", "output": "a\0.md"},
                       {"input": "notes.md", "output": "a" * 1030 + ".md"}):
            with self.assertRaises(ValueError):
                self.expand(spec, **values)
        with self.assertRaises(ValueError):
            commands.expand(spec, self.workspace, "[1]")
        with self.assertRaises(ValueError):
            commands.expand(spec, self.workspace, "{")

    def test_option_shaped_values_rejected(self):
        spec = make()
        with self.assertRaisesRegex(ValueError, "-"):
            self.expand(spec, input="--lua-filter=x.md", output="o.md")
        spec = make(argv=["{mode}"], arguments={"mode": {"kind": "enum", "values": ["-x", "y"]}})
        with self.assertRaises(ValueError):
            self.expand(spec, mode="-x")
        spec = make(argv=["{tag}"], arguments={"tag": {"kind": "pattern", "pattern": ".*"}})
        with self.assertRaises(ValueError):
            self.expand(spec, tag="-x")
        self.assertEqual(self.expand(make(), input="notes.md", output="o.md")[1], "./notes.md")

    def test_argv_keeps_spaces_and_unicode(self):
        (self.workspace / "Mein Bericht ü.md").write_text("x")
        argv = self.expand(make(), input="Mein Bericht ü.md", output="o.md")
        self.assertEqual(argv[1], "./Mein Bericht ü.md")
        self.assertEqual(len(argv), 3)

    def test_git_descriptor_gets_hook_guard(self):
        spec = make(name="git-status", program="/usr/bin/git", argv=["status", "--short"], arguments={})
        self.assertEqual(self.expand(spec), ["/usr/bin/git", "-c", "core.hooksPath=/dev/null",
                                             "-c", "core.fsmonitor=false", "-c", "safe.bareRepository=explicit",
                                             "status", "--short"])
        self.assertEqual(self.expand(make(), input="notes.md", output="o.md")[:2], ["/bin/cp", "./notes.md"])

    def test_cli_command_add_and_list(self):
        path = self.root / "copy.json"
        path.write_text(json.dumps(BASE))
        run = lambda *args: subprocess.run([sys.executable, "-m", "framex_agents", "--db", str(self.root / "cli.sqlite"), *args],
                                           env=os.environ | {"PYTHONPATH": os.pathsep.join([str(ROOT / "src")])},
                                           capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(run("command", "add", str(path)).stdout)["version"], 1)
        self.assertEqual(json.loads(run("command", "list").stdout)[0]["name"], "copy")


if __name__ == "__main__":
    unittest.main()
