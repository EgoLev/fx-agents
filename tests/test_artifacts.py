"""Recorded versions, native availability, isolation and bounded comparison reads."""
import json
import os
import time
import unittest
from unittest.mock import patch

import test_service as support
import test_web as web_support
from framex_agents.artifacts import ArtifactViews, observe
from framex_agents.artifacts import POLICY
from framex import Client
from framex_agents.runtime import digest, encode, event


class ArtifactTests(unittest.TestCase):
    setUp = support.ServiceTests.setUp
    close = support.ServiceTests.close
    open = support.ServiceTests.open
    submit = support.ServiceTests.submit
    request = support.ServiceTests.request
    http = web_support.WebTests.http
    raw = web_support.WebTests.raw

    def created(self, text="Saved version", path="result.md", ending=None):
        actions = [support.first({"kind": "write", "path": path, "text": text}, [path]),
                   ending or {"kind": "finish", "text": "Created the file."}]
        self.open({"Hello": actions})
        accepted = self.submit(options={"allow_write": True})
        self.service.work_once()
        self.views = ArtifactViews(self.service)
        self.message = accepted["message"]
        self.route = "/v1/ui/messages/" + self.message + "/artifacts"
        self.item = self.views.listing("alice", self.message)["artifacts"][0]
        return self.item

    def detail(self):
        return self.views.detail("alice", self.message, self.item["artifact"])

    def content(self):
        return self.views.content("alice", self.message, self.item["artifact"])[1]

    def test_recorded_bytes_and_proofs_are_read_only_and_historical(self):
        text = "Résumé\r\n<script>alert('data')</script>\n"
        item = self.created(text)
        self.assertEqual((item["state"], item["current_state"], item["download_allowed"]), ("recorded", "not_checked", True))
        with self.service.connect() as db:
            before = [tuple(row) for row in db.execute("SELECT * FROM calls")]
            events = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        detail = self.detail()
        self.assertEqual(detail["current_state"], "matches")
        self.assertIn("Derived by rule", detail["evidence"]["download_proof"])
        self.assertIn("artifact#current", detail["evidence"]["current_proof"])
        self.assertEqual(self.content(), text.encode())
        self.assertEqual(detail["sha256"], digest(text.encode()))
        with self.service.connect() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM calls")], before)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone()[0], events)
        self.close()
        self.open()
        self.views = ArtifactViews(self.service)
        self.assertEqual(self.content(), text.encode())

    def test_changed_or_deleted_current_file_never_replaces_recorded_bytes(self):
        self.created()
        (self.workspace / "result.md").write_text("Private later version")
        self.assertEqual(self.detail()["current_state"], "changed")
        self.assertNotIn("Private later version", json.dumps(self.detail()))
        self.assertEqual(self.content(), b"Saved version")
        (self.workspace / "result.md").unlink()
        self.assertEqual(self.detail()["current_state"], "missing")
        self.assertEqual(self.content(), b"Saved version")

    def test_recorded_change_is_literal_and_ignores_current_file(self):
        self.created("<script>literal</script>\nLast line")
        (self.workspace / "result.md").write_text("Unrelated current secret")
        change = self.views.change("alice", self.message, self.item["artifact"])
        self.assertFalse(change["before_exists"])
        self.assertIn("+<script>literal</script>", change["comparison"]["diff"])
        self.assertIn("No newline at end of file", change["comparison"]["diff"])
        self.assertNotIn("Unrelated current secret", json.dumps(change))
        base = self.http()
        route = self.route + "/" + self.item["artifact"] + "/change"
        self.assertEqual(self.request(base, route)[0], 200)
        self.assertEqual(self.request(base, self.route + "/" + "0" * 64 + "/change")[0], 404)

    def test_diff_bounds_never_claim_a_complete_comparison(self):
        from framex_agents.changes import compare
        self.assertEqual(compare(b"a\n", b"a\n")["identical"], True)
        too_large = compare(b"a\n" * 1001, b"b\n" * 1001)
        self.assertEqual((too_large["state"], too_large["complete"], too_large["identical"]), ("too_large", False, False))
        truncated = compare(b"a\n" * 350, b"b\n" * 350)
        self.assertEqual((truncated["state"], truncated["complete"]), ("available", False))
        self.assertLessEqual(len(truncated["diff"].encode()), 65536)

    def test_linked_special_oversized_or_reconfigured_paths_are_not_read(self):
        self.created()
        path = self.workspace / "result.md"
        path.unlink()
        outside = self.root / "outside"
        outside.mkdir()
        path.symlink_to(outside / "private.txt")
        (outside / "private.txt").write_text("Private")
        self.assertEqual(self.detail()["current_state"], "unavailable")
        path.unlink()
        os.mkfifo(path)
        started = time.monotonic()
        self.assertEqual(self.detail()["current_state"], "unavailable")
        self.assertLess(time.monotonic() - started, 3)
        path.unlink()
        path.write_bytes(b"A" * 262145)
        self.assertEqual(self.detail()["current_state"], "unavailable")
        self.assertEqual(self.content(), b"Saved version")
        self.service.principals["alice"]["workspace"] = str(outside)
        self.assertEqual(self.detail()["current_state"], "unavailable")
        self.assertEqual(self.content(), b"Saved version")
        for relative in ("../outside/private.txt", "/etc/passwd", ".", ""):
            self.assertEqual(observe(str(self.workspace), str(self.workspace), relative)["state"], "unavailable")

    def test_snapshot_of_file_from_blocked_task_is_not_completion(self):
        self.created(ending={"kind": "blocked", "text": "More work is needed."})
        detail = self.detail()
        self.assertEqual((detail["execution_status"], detail["workflow_status"], detail["state"]), ("finished", "blocked", "recorded"))
        self.assertTrue(detail["download_allowed"])

    def test_failed_and_unconfirmed_effects_have_no_download_even_if_file_exists(self):
        self.created()
        with self.service.connect() as db:
            task = db.execute("SELECT task FROM service_messages WHERE id=?", (self.message,)).fetchone()[0]
            for name, reply in (("pendingWrite", None), ("failedWrite", encode({"ok": False, "error": "refused"}))):
                db.execute("INSERT INTO calls VALUES(?,?,?,?,?)", (task, name, encode({"tool": "_praxis_write",
                    "parameters": {"path": "result.md", "text": "Saved version"}}), reply, time.time()))
            db.commit()
        items = self.views.listing("alice", self.message)["artifacts"]
        self.assertEqual([i["state"] for i in items], ["recorded", "unconfirmed", "failed"])
        self.assertEqual(items[1]["receipt_origin"], "pending_intent")
        from framex_agents.service import Conflict
        for item in items[1:]:
            with self.assertRaises(Conflict):
                self.views.content("alice", self.message, item["artifact"])
            with patch("framex_agents.artifacts.observe", side_effect=AssertionError("should not read a file")):
                self.assertEqual(self.views.detail("alice", self.message, item["artifact"])["current_state"], "unknown")

    def test_corrupt_reply_hash_or_content_is_not_downloadable(self):
        self.created()
        with self.service.connect() as db:
            row = db.execute("SELECT * FROM calls WHERE name=?", (self.item["call"],)).fetchone()
            request = json.loads(row["request"])
            request["parameters"]["text"] = "Changed journal content"
            db.execute("UPDATE calls SET request=? WHERE task=? AND name=?", (encode(request), row["task"], row["name"]))
            db.commit()
        detail = self.detail()
        self.assertEqual(detail["state"], "evidence_unavailable")
        self.assertFalse(detail["download_allowed"])

    def test_operator_reconciliation_is_explicitly_labelled(self):
        self.created()
        with self.service.connect() as db:
            row = db.execute("SELECT task FROM service_messages WHERE id=?", (self.message,)).fetchone()
            event(db, row[0], "operator_resolution", {"call": self.item["call"], "reason": "Verified externally"})
            db.commit()
        self.assertEqual(self.detail()["receipt_origin"], "operator_assertion")

    def test_http_static_opt_in_and_safe_exact_content(self):
        text = "\ufeff\x00\r\n<img src=x onerror=alert(1)>\n"
        self.created(text, "résumé.html")
        enabled, disabled = self.http(), self.http(False)
        content = self.route + "/" + self.item["artifact"] + "/content"
        code, headers, body = self.raw(enabled, content)
        self.assertEqual((code, body), (200, text.encode()))
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertIn("attachment;", headers["Content-Disposition"])
        self.assertIn(".recorded.txt", headers["Content-Disposition"])
        self.assertEqual(headers["X-Praxis-Content-SHA256"], digest(body))
        for route in (self.route, self.route + "/" + self.item["artifact"], content):
            self.assertEqual(self.request(disabled, route)[0], 404)
            self.assertEqual(self.request(enabled, route, headers={"Origin": "https://foreign.invalid"})[0], 403)
        self.assertEqual(self.request(enabled, self.route + "/" + "0" * 64)[0], 404)
        self.assertEqual(self.request(enabled, self.route + "/../../notes.txt")[0], 404)
        self.assertEqual(self.raw(enabled, content + "?path=notes.txt")[0], 400)

    def test_empty_and_maximum_size_versions_do_not_depend_on_json_expansion(self):
        self.created()
        # Historical write adapter contract permits 256 KiB. Do not dispatch an
        # oversized new model action; freeze that old receipt explicitly here.
        with self.service.connect() as db:
            row = db.execute("SELECT * FROM calls WHERE name=?", (self.item["call"],)).fetchone()
            request, reply = json.loads(row["request"]), json.loads(row["reply"])
            for text in ("", "\x00" * 262144):
                request["parameters"]["text"] = text
                reply["output"]["sha256"] = digest(text.encode())
                db.execute("UPDATE calls SET request=?,reply=? WHERE task=? AND name=?", (encode(request), encode(reply), row["task"], row["name"]))
                db.commit()
                self.assertEqual(self.content(), text.encode())
        base = self.http()
        code, _, body = self.raw(base, self.route + "/" + self.item["artifact"] + "/content")
        self.assertEqual((code, len(body)), (200, 262144))
        self.assertEqual(body, text.encode())

    def test_multiple_edits_and_restore_preserve_each_operation_version(self):
        self.config["alice"]["allow_edit"] = True
        first = {"kind": "read", "path": "notes.txt"}
        edit = lambda text, before: {"kind": "edit", "path": "notes.txt", "sha256": digest(before.encode()), "text": text}
        self.open({"Hello": [support.first(first, ["notes.txt"]), edit("Second", "Known source"), first,
                              edit("Third", "Second"), {"kind": "finish", "text": "Edited"}]})
        accepted = self.submit(options={"allow_edit": True})
        self.service.work_once()
        self.views = ArtifactViews(self.service)
        self.message = accepted["message"]
        items = self.views.listing("alice", self.message)["artifacts"]
        self.assertEqual(len(items), 2)
        self.assertEqual([self.views.content("alice", self.message, i["artifact"])[1] for i in items], [b"Second", b"Third"])
        self.assertEqual([self.views.detail("alice", self.message, i["artifact"])["current_state"] for i in items], ["changed", "matches"])
        changes = [self.views.change("alice", self.message, i["artifact"])["comparison"] for i in items]
        self.assertIn("-Known source", changes[0]["diff"])
        self.assertIn("+Second", changes[0]["diff"])
        self.assertIn("-Second", changes[1]["diff"])
        self.assertIn("+Third", changes[1]["diff"])
        with self.service.connect() as db:
            point = db.execute("SELECT * FROM file_checkpoints ORDER BY rowid DESC LIMIT 1").fetchone()
        self.service.fixtures["Undo"] = [support.first(first, ["notes.txt"]), {"kind": "restore", "path": "notes.txt",
            "checkpoint": point["id"], "sha256": point["after_sha256"]}, {"kind": "finish", "text": "Restored"}]
        child = self.submit("Undo", key="undo", conversation=accepted["conversation"], after=self.message, options={"allow_edit": True})
        self.service.work_once()
        restored = self.views.listing("alice", child["message"])["artifacts"][0]
        self.assertEqual((restored["operation"], restored["state"]), ("restore", "recorded"))
        self.assertEqual(self.views.content("alice", child["message"], restored["artifact"])[1], b"Second")
        change = self.views.change("alice", child["message"], restored["artifact"])
        self.assertIn("-Third", change["comparison"]["diff"])
        self.assertIn("+Second", change["comparison"]["diff"])
        with self.service.connect() as db:
            db.execute("UPDATE file_checkpoints SET content=? WHERE id=?", (b"Corrupt", point["id"]))
            db.commit()
        self.assertFalse(self.views.detail("alice", child["message"], restored["artifact"])["download_allowed"])
        from framex_agents.service import Conflict
        with self.assertRaises(Conflict):
            self.views.change("alice", child["message"], restored["artifact"])

    def test_queued_and_answer_only_tasks_have_no_file_proposals(self):
        self.open()
        accepted = self.submit()
        views = ArtifactViews(self.service)
        self.assertEqual(views.listing("alice", accepted["message"])["artifacts"], [])
        self.service.work_once()
        self.assertEqual(views.listing("alice", accepted["message"])["artifacts"], [])

    def test_missing_native_preconditions_never_authorize_a_download(self):
        with Client(support.BINARY) as client:
            client.load(POLICY.read_text() + '\na[artifact#receipt -> "success"; artifact#contentValid -> true; artifact#receiptMatches -> true].')
            self.assertEqual(client.query('a[artifact#downloadAllowed -> true]')["status"], "unknown")
            self.assertEqual(client.query('a[artifact#current -> "matches"]')["status"], "unknown")

    def test_complete_bounded_listing_does_not_silently_drop_versions(self):
        self.created()
        with self.service.connect() as db:
            row = db.execute("SELECT * FROM calls WHERE name=?", (self.item["call"],)).fetchone()
            for number in range(31):
                db.execute("INSERT INTO calls VALUES(?,?,?,?,?)", (row["task"], "historical-" + str(number), row["request"], row["reply"], row["started"]))
            db.commit()
        items = self.views.listing("alice", self.message)["artifacts"]
        self.assertEqual(len(items), 32)
        self.assertEqual(len({item["artifact"] for item in items}), 32)
        self.assertTrue(all(item["download_allowed"] for item in items))
        with self.service.connect() as db:
            db.execute("INSERT INTO calls VALUES(?,?,?,?,?)", (row["task"], "over-bound", row["request"], row["reply"], row["started"]))
            db.commit()
        from framex_agents.service import Conflict
        with self.assertRaisesRegex(Conflict, "32-effect"):
            self.views.listing("alice", self.message)


if __name__ == "__main__":
    unittest.main()
