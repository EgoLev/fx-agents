"""Native edit gates, checkpoint durability, guarded undo and scoped service use."""
import json
import os
from pathlib import Path
import stat
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as assistant_contract
import test_service as service_contract
import test_schedules as schedule_contract
from framex_agents import catalog, editing
from framex_agents.runtime import create, digest, handle
from framex_agents.service import Service

BINARY = ROOT / ".venv/bin/framex"
first, finish = assistant_contract.first, assistant_contract.finish
ORIGINAL = "Original research notes"


def read(path="notes.txt"):
    return {"kind": "read", "path": path}


def edit(text="Revised notes", before=ORIGINAL, path="notes.txt"):
    return {"kind": "edit", "path": path, "sha256": digest(before.encode()), "text": text}


def restore(item):
    return {"kind": "restore", "path": item["path"], "sha256": item["after_sha256"], "checkpoint": item["id"]}


class EditingTests(unittest.TestCase):
    setUp = assistant_contract.HybridTests.setUp
    create = assistant_contract.HybridTests.create
    run_task = assistant_contract.HybridTests.run_task
    calls = assistant_contract.HybridTests.calls
    serve = assistant_contract.HybridTests.serve

    def checkpoints(self, task):
        return editing.summaries(self.db, task)

    def changed(self):
        task = self.create([first(read(), ["notes.txt"]), edit(), finish()], allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        return task, self.checkpoints(task)[0]

    def direct(self):
        task = self.create([first(finish())], allow_edit=True)
        self.invoke(task, "readCall", "_praxis_read", {"path": "notes.txt"})
        return task

    def invoke(self, task, call, tool="_praxis_edit", parameters=None):
        values = {k: v for k, v in edit().items() if k != "kind"} if parameters is None else parameters
        with patch.dict(os.environ, {"PRAXIS_BINARY": str(BINARY)}):
            return handle(self.db, task, {"id": 1, "call": call, "tool": tool, "parameters": values})

    def test_edit_checkpoint_proof_mode_and_historical_replay(self):
        file = self.workspace / "notes.txt"
        file.chmod(0o640)
        task, point = self.changed()
        self.assertEqual(file.read_text(), "Revised notes")
        self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o640)
        raw = self.db.execute("SELECT * FROM file_checkpoints WHERE id=?", (point["id"],)).fetchone()
        self.assertEqual(raw["content"], ORIGINAL.encode())
        self.assertTrue(point["confirmed"])
        self.assertIn("Derived by rule", raw["evidence"])
        calls = self.calls(task)
        file.write_text("Later independent change")
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.calls(task), calls)
        self.assertEqual(self.checkpoints(task), [point])
        self.assertEqual(file.read_text(), "Later independent change")

    def test_create_grant_does_not_grant_edit_and_edit_does_not_grant_create(self):
        task = self.create([first(read()), edit(), {"kind": "blocked", "text": "No edit permission"}], allow_write=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertEqual(self.calls(task, "_praxis_edit"), [])
        self.assertEqual(self.checkpoints(task), [])
        task = self.create([first({"kind": "write", "path": "new.txt", "text": "No"}), finish()], allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertFalse((self.workspace / "new.txt").exists())

    def test_missing_read_gets_native_feedback_then_repairs(self):
        task = self.create([first(edit(), ["notes.txt"]), read(), edit(), finish()], allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertIn("Read this path", self.calls(task, "_praxis_feedback")[0]["reply"])
        self.assertEqual(len(self.calls(task, "_praxis_edit")), 1)

    def test_wrong_read_hash_and_completion_reserve_do_not_dispatch(self):
        for options, action, phrase in (({}, edit(before="invented"), "Read this path"),
                                        ({"steps": 3}, edit(), "Completion reserve")):
            task = self.create([first(read()), action, {"kind": "blocked", "text": "Cannot edit"}], allow_edit=True, **options)
            self.assertEqual(self.run_task(task)["status"], "blocked")
            self.assertEqual(self.calls(task, "_praxis_edit"), [])
            self.assertIn(phrase, self.calls(task, "_praxis_feedback")[0]["reply"])

    def test_changed_file_requires_new_read_and_replanning(self):
        def change_on_second_request(request):
            if json.loads(request["messages"][1]["content"])["step"] == 2:
                (self.workspace / "notes.txt").write_text("Changed externally")
        self.serve([first(read(), ["notes.txt"]), edit(), read(), edit(before="Changed externally"), finish()],
                   on_request=change_on_second_request)
        task = self.create(None, allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        replies = [json.loads(c["reply"]) for c in self.calls(task, "_praxis_edit")]
        self.assertFalse(replies[0]["ok"])
        self.assertIn("changed since", replies[0]["error"])
        self.assertTrue(replies[1]["ok"])
        row = self.db.execute("SELECT content FROM file_checkpoints WHERE task=?", (task,)).fetchone()
        self.assertEqual(row[0], b"Changed externally")

    def test_audit_uses_latest_effect_for_multiple_edits(self):
        task = self.create([first(read(), ["notes.txt"]), edit(), read(), edit("Final notes", "Revised notes"), finish()], allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        checks = json.loads(self.calls(task, "_praxis_audit")[0]["reply"])["evidence"]["checks"]
        self.assertEqual([c["sha256"] for c in checks if "path" in c], [digest(b"Final notes")])
        self.assertEqual(len(self.checkpoints(task)), 2)

    def test_existing_file_and_prose_do_not_satisfy_unperformed_change(self):
        task = self.create([first(finish("I edited it"), ["notes.txt"]), {"kind": "blocked", "text": "No effect"}], allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertFalse(json.loads(self.calls(task, "_praxis_audit")[0]["reply"])["output"]["verified"])

    def test_created_file_can_be_edited_and_restored_within_the_same_task(self):
        responses = [first({"kind": "write", "path": "new.txt", "text": "Draft"}, ["new.txt"]), read("new.txt"),
                     edit("Revision", "Draft", "new.txt"), read("new.txt"), {}, finish()]
        def select_checkpoint(request):
            context = json.loads(request["messages"][1]["content"])
            if context["step"] == 5:
                effect = next(r["reply"]["output"] for r in context["observations"] if r["tool"] == "_praxis_edit")
                responses[4] = {"kind": "restore", "path": "new.txt", "sha256": effect["sha256"], "checkpoint": effect["checkpoint"]}
        self.serve(responses, on_request=select_checkpoint)
        task = self.create(None, allow_write=True, allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual((self.workspace / "new.txt").read_text(), "Draft")
        self.assertEqual(len(self.checkpoints(task)), 2)

    def test_external_change_after_edit_fails_completion(self):
        def change(request):
            if json.loads(request["messages"][1]["content"])["step"] == 3:
                (self.workspace / "notes.txt").write_text("Changed after edit")
        self.serve([first(read(), ["notes.txt"]), edit(), finish(), {"kind": "blocked", "text": "Hash changed"}], on_request=change)
        task = self.create(None, allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertTrue(self.checkpoints(task)[0]["confirmed"])

    def test_escaping_artifact_after_edit_is_a_failed_audit_not_lost_evidence(self):
        task, _ = self.changed()
        file = self.workspace / "notes.txt"
        file.unlink()
        outside = self.root / "external.txt"
        outside.write_text("Revised notes")
        file.symlink_to(outside)
        reply = self.invoke(task, "newAudit", "_praxis_audit", {"number": 4})
        self.assertTrue(reply["ok"])
        self.assertFalse(reply["output"]["verified"])

    def test_explicit_continuation_restores_and_can_redo(self):
        parent, point = self.changed()
        task = self.create([first(read(), ["notes.txt"]), restore(point), finish()], parent=parent, allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual((self.workspace / "notes.txt").read_text(), ORIGINAL)
        undo_point = self.checkpoints(task)[0]
        redo = self.create([first(read(), ["notes.txt"]), restore(undo_point), finish()], parent=task, allow_edit=True)
        self.assertEqual(self.run_task(redo)["status"], "completed")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "Revised notes")

    def test_continuation_does_not_inherit_edit_grant_or_checkpoint_scope(self):
        parent, point = self.changed()
        task = self.create([first(read()), restore(point), {"kind": "blocked", "text": "No permission"}], parent=parent)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        self.assertEqual(config["editing"]["checkpoints"], [])
        self.assertEqual(self.calls(task, "_praxis_restore"), [])

    def test_unselected_checkpoint_cannot_be_restored_even_with_edit_grant(self):
        _, point = self.changed()
        task = self.create([first(read()), restore(point), {"kind": "blocked", "text": "Unselected checkpoint"}], allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.assertEqual(self.calls(task, "_praxis_restore"), [])
        self.assertIn("selected scope", self.calls(task, "_praxis_feedback")[0]["reply"])

    def test_restore_does_not_overwrite_intervening_change_or_corrupt_preimage(self):
        parent, point = self.changed()
        (self.workspace / "notes.txt").write_text("Later version")
        proposal = restore(point) | {"sha256": digest(b"Later version")}
        task = self.create([first(read()), proposal, finish()], parent=parent, allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.calls(task, "_praxis_restore"), [])
        self.assertEqual((self.workspace / "notes.txt").read_text(), "Later version")
        with self.db:
            self.db.execute("UPDATE file_checkpoints SET content=? WHERE id=?", (b"Corrupt", point["id"]))
        binding = editing.bind(self.db, True, parent, self.workspace)
        self.assertIsNone(editing.checkpoint(self.db, "other", binding, restore(point)))

    def test_context_carries_checkpoint_references_and_omits_duplicate_edit_text(self):
        parent, point = self.changed()
        received = self.serve([first(read(), ["notes.txt"]), restore(point), finish()])
        task = self.create(None, parent=parent, allow_edit=True)
        self.assertEqual(self.run_task(task)["status"], "completed")
        context = json.loads(received[0]["messages"][1]["content"])
        self.assertEqual(context["editing"]["selected_checkpoints"][0]["id"], point["id"])
        self.assertNotIn("content", context["editing"]["selected_checkpoints"][0])
        contexts = [json.loads(r[0])["content"] for r in self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq", (parent,))]
        observed = next(r for r in contexts[-1]["observations"] if r["tool"] == "_praxis_edit")
        self.assertNotIn("text", observed["parameters"])
        self.assertEqual(observed["parameters"]["text_reference"]["sha256"], digest(b"Revised notes"))

    def test_failure_before_checkpoint_commit_never_replaces_target(self):
        task = self.direct()
        original = editing.event
        def fail(db, task, kind, payload):
            if kind == "file_checkpoint":
                raise RuntimeError("Injected checkpoint commit failure")
            return original(db, task, kind, payload)
        with patch.object(editing, "event", side_effect=fail), patch.object(editing.os, "replace") as replace:
            with self.assertRaisesRegex(RuntimeError, "commit failure"):
                self.invoke(task, "changeCall")
            replace.assert_not_called()
        self.assertEqual(self.checkpoints(task), [])
        self.assertEqual((self.workspace / "notes.txt").read_text(), ORIGINAL)
        self.assertIsNone(self.calls(task, "_praxis_edit")[0]["reply"])

    def test_failure_after_replace_preserves_preimage_and_refuses_retry(self):
        task = self.direct()
        original = os.replace
        def crash(source, target):
            original(source, target)
            raise RuntimeError("Injected crash after replacement")
        with patch.object(editing.os, "replace", side_effect=crash):
            with self.assertRaisesRegex(RuntimeError, "after replacement"):
                self.invoke(task, "changeCall")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "Revised notes")
        point = self.checkpoints(task)[0]
        self.assertEqual((point["state"], point["confirmed"]), ("prepared", False))
        self.assertEqual(self.db.execute("SELECT content FROM file_checkpoints").fetchone()[0], ORIGINAL.encode())
        with self.assertRaisesRegex(ValueError, "uncertain"):
            self.invoke(task, "changeCall")
        self.assertFalse(self.invoke(task, "auditCall", "_praxis_audit", {"number": 2})["output"]["verified"])
        with self.assertRaisesRegex(ValueError, "uncertain"):
            self.run_task(task)

    def test_failure_committing_reply_does_not_make_checkpoint_restorable(self):
        from framex_agents import runtime
        task = self.direct()
        original = runtime.event
        def fail(db, task, kind, payload):
            if kind == "result" and payload["call"] == "changeCall":
                raise RuntimeError("Injected receipt commit failure")
            return original(db, task, kind, payload)
        with patch.object(runtime, "event", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "receipt commit"):
                self.invoke(task, "changeCall")
        point = self.checkpoints(task)[0]
        self.assertEqual((point["state"], point["confirmed"]), ("applied", False))
        self.assertEqual((self.workspace / "notes.txt").read_text(), "Revised notes")
        self.assertIsNone(editing.checkpoint(self.db, task, {"checkpoints": []}, restore(point)))
        self.assertIsNone(self.calls(task, "_praxis_edit")[0]["reply"])

    def test_unchanged_or_missing_target_is_a_known_refusal(self):
        task = self.direct()
        unchanged = {k: v for k, v in edit(ORIGINAL).items() if k != "kind"}
        self.assertIn("unchanged", self.invoke(task, "noChange", parameters=unchanged)["error"])
        (self.workspace / "notes.txt").unlink()
        self.assertFalse(self.invoke(task, "missingChange")["ok"])
        self.assertFalse((self.workspace / "notes.txt").exists())
        self.assertEqual(self.checkpoints(task), [])

    def test_change_during_staging_is_refused_without_losing_checkpoint(self):
        task = self.direct()
        original = editing.snapshot
        count = 0
        def race(*args):
            nonlocal count
            count += 1
            if count == 2:
                (self.workspace / "notes.txt").write_text("Concurrent version")
            return original(*args)
        with patch.object(editing, "snapshot", side_effect=race):
            reply = self.invoke(task, "changeCall")
        self.assertFalse(reply["ok"])
        self.assertEqual((self.workspace / "notes.txt").read_text(), "Concurrent version")
        self.assertEqual(self.checkpoints(task)[0]["state"], "refused")
        self.assertEqual(list(self.workspace.glob(".praxis-*.tmp")), [])

    def test_cleanup_failure_keeps_confirmed_receipt_and_preimage(self):
        task = self.direct()
        original = Path.unlink
        def fail(path, *args, **kwargs):
            if path.name.startswith(".praxis-"):
                raise OSError("Injected cleanup failure")
            return original(path, *args, **kwargs)
        with patch.object(Path, "unlink", fail):
            self.assertTrue(self.invoke(task, "changeCall")["ok"])
        self.assertTrue(self.checkpoints(task)[0]["confirmed"])
        self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE kind='file_staging_cleanup_failed'").fetchone())

    def test_links_special_files_metadata_and_non_utf8_are_not_replaced(self):
        file = self.workspace / "notes.txt"
        (self.workspace / "link").symlink_to(file)
        (self.workspace / "outside").symlink_to(self.root)
        os.mkfifo(self.workspace / "pipe")
        (self.workspace / "binary").write_bytes(b"\xff")
        (self.workspace / "large").write_bytes(b"x" * 262145)
        for name in ("link", "outside/anything", "pipe", "binary", "large", "../notes.txt", "/tmp/anything"):
            with self.subTest(name=name), self.assertRaises((OSError, ValueError)):
                editing.snapshot(self.workspace, name)
        os.link(file, self.workspace / "hardlink")
        with self.assertRaises(ValueError):
            editing.snapshot(self.workspace, "notes.txt")
        (self.workspace / "hardlink").unlink()
        if hasattr(os, "setxattr"):
            os.setxattr(file, "user.praxis-test", b"preserve")
        else:  # macOS: Python has no os.setxattr; set it through the C library.
            import ctypes, ctypes.util
            libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
            libc.setxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
            self.assertEqual(libc.setxattr(os.fsencode(file), b"user.praxis-test", b"preserve", 8, 0, 0), 0)
        with self.assertRaises(ValueError):
            editing.snapshot(self.workspace, "notes.txt")

    def test_all_native_admission_evidence_is_required_and_shapes_are_bounded(self):
        observations = {key: True for key in ("granted", "active", "sourceKnown", "fileEligible", "expectedMatches", "replacementFits", "different", "checkpointKnown")}
        self.assertTrue(editing.project(BINARY, editing.POLICY.read_text(), **observations)[0])
        for key in observations:
            with self.subTest(missing=key):
                self.assertFalse(editing.project(BINARY, editing.POLICY.read_text(), **{k:v for k,v in observations.items() if k != key})[0])
        for action in (edit() | {"permission": True}, edit("x" * 65537), edit() | {"sha256": "x" * 65}):
            self.assertEqual(catalog.normalize(action)["kind"], "invalid")

    def test_frozen_v09_task_keeps_original_catalog_context_and_policy(self):
        historical = json.loads((ROOT / "tests/fixtures/assistant-v09.json").read_text())
        task = create(self.db, historical["goal"], historical["source"], BINARY, self.workspace,
                      historical["allowed"], assistant=historical["config"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        context = json.loads(self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_context'", (task,)).fetchone()[0])["content"]
        self.assertEqual(context["context_version"], "praxis-context-4")
        self.assertNotIn("editing", context)
        self.assertNotIn("edit", context["policy"]["available_action_kinds"])


class EditingServiceTests(unittest.TestCase):
    setUp = service_contract.ServiceTests.setUp
    close = service_contract.ServiceTests.close
    open = service_contract.ServiceTests.open
    http = service_contract.ServiceTests.http
    request = service_contract.ServiceTests.request

    def test_ceiling_frozen_queue_restart_and_owned_checkpoint_status(self):
        actions = [first(read(), ["notes.txt"]), edit(before="Known source"), finish()]
        self.open({"Edit": actions})
        payload = {"idempotency_key": "edit", "request": "Edit", "options": {"allow_edit": True}}
        with self.assertRaises(PermissionError):
            self.service.submit("alice", payload)
        self.close()
        self.config["alice"]["allow_edit"] = True
        svc = self.open({"Edit": actions})
        accepted = svc.submit("alice", payload)
        self.close()
        svc = self.open({"Edit": [first(finish("Changed fixture must not replace pinned work"))]})
        self.assertTrue(svc.work_once())
        state = svc.status("alice", accepted["message"])
        self.assertEqual(state["workflow_status"], "completed")
        self.assertTrue(state["checkpoints"][0]["confirmed"])
        base = self.http()
        self.assertEqual(self.request(base, "/v1/messages/" + accepted["message"])[1]["checkpoints"], state["checkpoints"])
        follow = svc.submit("alice", {"idempotency_key": "again", "request": "Edit", "conversation": accepted["conversation"], "after": accepted["message"]})
        svc.work_once()
        with svc.connect() as db:
            task = svc.status("alice", follow["message"])["task"]
            config = json.loads(db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
            self.assertFalse(config["editing"]["enabled"])
            self.assertEqual(config["editing"]["checkpoints"], [])

    def test_scheduled_edit_keeps_explicit_grant_and_inbox_hash_evidence(self):
        self.config["alice"]["allow_edit"] = True
        now = schedule_contract.timestamp("2026-09-26T12:00:00Z")
        actions = [first(read(), ["notes.txt"]), edit(before="Known source"), finish()]
        svc = self.open({"Edit": actions}, clock=lambda: now)
        accepted = svc.scheduler.create("alice", {"idempotency_key": "scheduled-edit", "request": "Edit", "options": {"allow_edit": True}, "notify": "changes",
            "timing": {"at": schedule_contract.iso(now), "count": 1, "interval_seconds": 0, "grace_seconds": 60}})
        self.assertTrue(svc.work_once())
        outcome = svc.scheduler.status("alice", accepted["schedule"])["occurrences"][0]["outcome"]
        self.assertEqual(outcome["workflow_status"], "completed")
        self.assertEqual((self.workspace / "notes.txt").read_text(), "Revised notes")
        self.assertEqual(len(svc.scheduler.notifications("alice")["notifications"]), 1)
        self.assertFalse(svc.work_once())


if __name__ == "__main__":
    unittest.main()
