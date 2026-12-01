"""Lexical discovery boundaries, versioned source evidence and native gates."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
from framex_agents import catalog, openrouter, retrieval
from framex_agents.assistant import create_assistant

BINARY = ROOT / ".venv/bin/framex"


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)

    def test_literal_unicode_quotes_versions_and_withdrawal(self):
        path = self.workspace / "meeting.md"
        text = "Meeting notes\nGrüsse: Maya übernimmt Getränke.\n<script>untrusted()</script>\n"
        path.write_text(text)
        result, evidence = retrieval.search(self.workspace, "GRÜSSE Getränke")
        hit = json.loads(result["results"])[0]
        self.assertTrue(result["complete"])
        self.assertEqual(hit["line"], 2)
        self.assertIn(hit["quote"], text)
        self.assertEqual(hit["sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(evidence["inventory"][0]["sha256"], hit["sha256"])
        path.write_text("Corrected: Maya brings a different drink.\n")
        updated, _ = retrieval.search(self.workspace, "Maya")
        self.assertNotEqual(json.loads(updated["results"])[0]["sha256"], hit["sha256"])
        path.unlink()
        removed, _ = retrieval.search(self.workspace, "Maya")
        self.assertEqual(json.loads(removed["results"]), [])
        self.assertEqual(hit["sha256"], hashlib.sha256(text.encode()).hexdigest())

    def test_foreign_symlinks_binary_oversized_and_limits_never_establish_absence(self):
        with tempfile.TemporaryDirectory() as outside:
            secret = Path(outside) / "outside.md"
            secret.write_text("PRIVATE-OUTSIDE-NEEDLE")
            (self.workspace / "link.md").symlink_to(secret)
            (self.workspace / "binary.txt").write_bytes(b"\xffNEEDLE")
            (self.workspace / "large.txt").write_text("x" * (retrieval.FILE_BYTES + 1))
            result, evidence = retrieval.search(self.workspace, "NEEDLE")
            self.assertFalse(result["complete"])
            self.assertEqual(json.loads(result["results"]), [])
            self.assertNotIn("PRIVATE-OUTSIDE", json.dumps((result, evidence)))
        (self.workspace / "one.txt").write_text("needle")
        with patch("framex_agents.retrieval.MAX_FILES", 0):
            partial, _ = retrieval.search(self.workspace, "needle")
        self.assertFalse(partial["complete"])
        with patch("framex_agents.retrieval.METADATA_BYTES", 1):
            partial, evidence = retrieval.search(self.workspace, "needle")
        self.assertFalse(partial["complete"])
        self.assertIn("metadata_bound", evidence["limits_reached"])

    def test_bounded_thousand_file_discovery_has_exact_source_identity(self):
        for index in range(1000):
            (self.workspace / f"document-{index:04}.md").write_text(f"Document {index}.\nUnique reference item{index:04}.\n")
        for index in (0, 499, 999):
            result, evidence = retrieval.search(self.workspace, f"item{index:04}")
            self.assertTrue(result["complete"], evidence["limits_reached"])
            self.assertEqual(result["scanned_files"], 1000)
            self.assertEqual(json.loads(result["results"])[0]["path"], f"document-{index:04}.md")
        truncated, _ = retrieval.search(self.workspace, "Document")
        self.assertEqual(len(json.loads(truncated["results"])), 5)
        self.assertEqual(truncated["omitted_hits"], 995)

    def test_query_and_catalogue_boundaries(self):
        for value in ("", ".*", " ".join(str(i) for i in range(13)), "a" * 401):
            with self.assertRaises(ValueError):
                retrieval.search(self.workspace, value)
        self.assertNotIn("find_files", catalog.specs())
        self.assertIn("find_files", catalog.specs(catalog.manifest(with_retrieval=True)))
        catalog.validate_pinned(catalog.manifest())


class NativeRetrievalTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def test_search_is_optional_and_never_satisfies_a_required_input_read(self):
        task = create_assistant(self.db, "Find source notes and create out.txt", BINARY, self.workspace,
            allow_retrieval=True, allow_write=True, dialogue_version=openrouter.VERSION,
            fixture=[{"inputs": ["notes.txt"], "outputs": ["out.txt"]},
                     {"kind": "find_files", "query": "research notes"},
                     {"kind": "write", "path": "out.txt", "text": "Premature output"},
                     {"kind": "read", "path": "notes.txt"},
                     {"kind": "write", "path": "out.txt", "text": "Output after reading"},
                     {"kind": "respond", "answer": "Saved out.txt."}])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", {k:v for k,v in result.items() if k not in {"stdout", "stderr"}})
        self.assertEqual(len(self.calls(task, "_praxis_find_files")), 1)
        self.assertEqual(len(self.calls(task, "_praxis_write")), 1)
        self.assertEqual((self.workspace / "out.txt").read_text(), "Output after reading")
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        self.assertEqual(config["tool_manifest"]["version"], "praxis-actions-9")
        self.assertIn("workspace.search", config["capability_grants"])
        old_count = len(self.calls(task))
        (self.workspace / "notes.txt").write_text("Changed after the run")
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task)), old_count)

    def test_disabled_discovery_has_no_tool_or_capability(self):
        task = create_assistant(self.db, "Find notes", BINARY, self.workspace,
            fixture=[{"contract": {"mode": "answer", "paths": []}, "action": {"kind": "find_files", "query": "notes"}},
                     {"contract": {"mode": "answer", "paths": []}, "action": {"kind": "finish", "text": "No search executed."}}])
        self.run_task(task)
        self.assertFalse(self.calls(task, "_praxis_find_files"))
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        self.assertEqual(config["tool_manifest"]["version"], "praxis-actions-8")
        self.assertNotIn("workspace.search", config["capability_grants"])


if __name__ == "__main__":
    unittest.main()
