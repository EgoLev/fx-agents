"""Durable conversations, real loopback transport and process failure boundaries."""
import concurrent.futures
from contextlib import closing
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import skills
from framex_agents.runtime import database, handle, run, stop_task
from framex_agents.service import Conflict, NotFound, Service
from framex_agents.service_http import server

BINARY = ROOT / ".venv/bin/framex"


def first(action, paths=()):
    return {"contract": {"mode": "files" if paths else "answer", "paths": list(paths)}, "action": action}


def answer(text="Recorded answer"):
    return [first({"kind": "finish", "text": text})]


def wait_for(function, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = function()
        if value:
            return value
        time.sleep(0.03)
    raise AssertionError("Timed out waiting for the observed state")


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "alice"
        self.workspace.mkdir()
        (self.workspace / "notes.txt").write_text("Known source")
        self.path = self.root / "state.sqlite"
        # The one local user (no sign-in): every request acts in this scope.
        self.config = {"alice": {"workspace": str(self.workspace), "allow_write": True, "allow_memory_write": False,
                                 "memories": [], "skills": []}}
        env = patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join([str(ROOT / "src")])})
        env.start()
        self.addCleanup(env.stop)
        self.service = None
        self.addCleanup(self.close)

    def close(self):
        if self.service:
            self.service.close()
            self.service = None

    def open(self, fixtures=None, **kwargs):
        self.service = Service(self.path, BINARY, self.config, fixtures=fixtures if fixtures is not None else {"Hello": answer()}, **kwargs)
        return self.service

    def submit(self, request="Hello", key="one", owner="alice", **fields):
        return self.service.submit(owner, {"idempotency_key": key, "request": request, **fields})

    def status(self, accepted, owner="alice"):
        return self.service.status(owner, accepted["message"])

    def http(self):
        http = server(self.service)
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.03})
        thread.start()
        def cleanup():
            http.shutdown()
            http.server_close()
            thread.join(timeout=3)
        self.addCleanup(cleanup)
        return f"http://127.0.0.1:{http.server_port}"

    def request(self, base, route, data=None, headers=None):
        body = json.dumps(data).encode() if data is not None else None
        provided = {"Content-Type": "application/json"}
        provided.update(headers or {})
        request = urllib.request.Request(base + route, data=body, headers=provided)
        try:
            response = urllib.request.urlopen(request, timeout=8)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def test_commands_need_the_principal_ceiling_and_a_fresh_selection(self):
        self.config["alice"]["commands"] = ["docx"]
        self.open()
        self.assertEqual(self.service.options("alice", {})["allow_commands"], None)
        self.assertEqual(self.service.options("alice", {"allow_commands": ["docx"]})["allow_commands"], ["docx"])
        with self.assertRaises(PermissionError):
            self.service.options("alice", {"allow_commands": ["pdf"]})
        with self.assertRaises(ValueError):
            self.service.options("alice", {"allow_commands": []})
        self.close()
        self.config["alice"]["commands"] = ["Bad Name"]
        with self.assertRaises(ValueError):
            self.open()

    def test_delivery_deduplication_concurrent_submit_and_body_conflict(self):
        svc = self.open()
        payload = {"idempotency_key": "stable-delivery", "request": "Hello"}
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(lambda _: svc.submit("alice", payload), range(4)))
        self.assertEqual(len({r["message"] for r in receipts}), 1)
        self.assertEqual(sum(not r["duplicate"] for r in receipts), 1)
        with self.assertRaises(Conflict):
            svc.submit("alice", payload | {"request": "Changed"})
        self.assertTrue(svc.work_once())
        state = svc.status("alice", receipts[0]["message"])
        self.assertEqual((state["execution_status"], state["workflow_status"]), ("finished", "completed"))
        self.assertIn("svc#next", state["control_evidence"]["native"]["proof"])
        self.assertTrue(svc.submit("alice", payload)["duplicate"])
        self.assertFalse(svc.work_once())
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)

    def test_queued_request_survives_restart_with_original_fixture(self):
        self.open({"Hello": answer("ORIGINAL_FIXTURE")})
        accepted = self.submit()
        self.close()
        svc = self.open({"Hello": answer("CHANGED_FIXTURE")})
        self.assertTrue(svc.work_once())
        self.assertEqual(self.status(accepted)["answer"], "ORIGINAL_FIXTURE")

    def test_a_conversation_is_hidden_from_the_list_not_deleted(self):
        svc = self.open()
        accepted = self.submit()
        conversation = accepted["conversation"]
        with self.assertRaises(Exception) as busy:
            svc.hide_conversation("alice", conversation)
        self.assertIn("läuft noch", str(busy.exception))
        svc.stop("alice", accepted["message"])
        self.assertEqual(svc.hide_conversation("alice", conversation), {"conversation": conversation, "hidden": True})
        self.assertEqual(svc.ui_conversations("alice")["conversations"], [])
        self.assertEqual(svc.status("alice", accepted["message"])["message"], accepted["message"])
        svc.hide_conversation("alice", conversation, hidden=False)
        self.assertEqual([c["conversation"] for c in svc.ui_conversations("alice")["conversations"]], [conversation])

    def test_queued_stop_is_durable_idempotent_and_dispatches_nothing(self):
        svc = self.open()
        accepted = self.submit()
        svc.stop("alice", accepted["message"])
        svc.stop("alice", accepted["message"])
        self.assertEqual(self.status(accepted)["execution_status"], "stopped")
        self.close()
        svc = self.open()
        self.assertFalse(svc.work_once())
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM service_events WHERE kind='stop_requested'").fetchone()[0], 1)

    def test_successor_preserves_conversation_but_not_permissions(self):
        fixtures = {"Ask me": [first({"kind": "ask", "text": "Which output?"})],
                    "Use second.txt": [first({"kind": "write", "path": "second.txt", "text": "No inherited rights"}, ["second.txt"]),
                                        {"kind": "blocked", "text": "Writing was not granted"}]}
        svc = self.open(fixtures)
        parent = self.submit("Ask me", options={"allow_write": True})
        child = self.submit("Use second.txt", "two", conversation=parent["conversation"], after=parent["message"])
        with self.assertRaises(Conflict):
            self.submit("Use second.txt", "stale", conversation=parent["conversation"], after=parent["message"])
        self.assertTrue(svc.work_once())
        self.assertTrue(svc.work_once())
        state = self.status(child)
        self.assertEqual((state["execution_status"], state["workflow_status"]), ("finished", "blocked"))
        self.assertFalse((self.workspace / "second.txt").exists())
        with svc.connect() as db:
            config = json.loads(db.execute("SELECT config FROM assistant_tasks WHERE task=?", (state["task"],)).fetchone()[0])
            self.assertFalse(config["allow_write"])
            self.assertEqual(config["conversation"][0]["text"], "Ask me")
            self.assertEqual(config["conversation"][1]["text"]["answer"], "Which output?")

    def test_stopped_unexecuted_parent_remains_in_successor_history(self):
        svc = self.open({"Original": answer(), "Correction": answer()})
        parent = self.submit("Original")
        child = self.submit("Correction", "two", conversation=parent["conversation"], after=parent["message"])
        svc.stop("alice", parent["message"])
        svc.work_once()
        with svc.connect() as db:
            state = self.status(child)
            config = json.loads(db.execute("SELECT config FROM assistant_tasks WHERE task=?", (state["task"],)).fetchone()[0])
            self.assertEqual(config["conversation"][0]["text"], "Original")
            self.assertEqual(config["conversation"][1]["text"]["status"], "execution_stopped")

    def test_provisioned_ceiling_boundaries(self):
        svc = self.open()
        accepted = self.submit()
        with self.assertRaises(NotFound):
            svc.status("alice", "0" * 32)
        with self.assertRaises(NotFound):
            self.submit(key="unknown", conversation="0" * 32, after=accepted["message"])
        for options in ({"allow_edit": True}, {"allow_memory_write": True}, {"memory_profile": "private"}, {"skill_names": ["unlisted"]}):
            with self.assertRaises(PermissionError):
                self.submit(key="ungranted", options=options)
        with self.assertRaises(ValueError):
            self.submit(key="actor", actor="alice")
        with self.assertRaises(ValueError):
            self.submit(key="workspace", options={"workspace": str(self.workspace)})

    def test_queue_bound_and_lease_excludes_other_writers(self):
        svc = self.open(queue_limit=1)
        accepted = self.submit()
        with self.assertRaises(Conflict):
            self.submit(key="second")
        self.assertTrue(self.submit()["duplicate"])
        with self.assertRaises(Conflict):
            Service(self.path, BINARY, self.config, fixtures={"Hello": answer()})
        svc.stop("alice", accepted["message"])
        self.submit(key="second")

    def test_configuration_change_rejects_queue_without_creating_a_task(self):
        self.open()
        accepted = self.submit(options={"allow_write": True})
        self.close()
        self.config["alice"]["allow_write"] = False
        svc = self.open()
        self.assertFalse(svc.work_once())
        self.assertEqual(self.status(accepted)["execution_status"], "rejected")
        self.assertIsNone(self.status(accepted)["task"])

    def test_database_alias_cannot_bypass_the_service_lease(self):
        self.open()
        alias = self.root / "alias.sqlite"
        alias.symlink_to(self.path)
        result = subprocess.run([str(ROOT / "bin/framex-agents"), "--db", str(alias), "list"],
                                capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FrameX-Agents:", result.stderr)
        self.assertFalse(Path(str(alias) + ".lock").exists())
        with self.assertRaises(Conflict):
            Service(alias, BINARY, self.config)
        self.close()
        result = subprocess.run([str(ROOT / "bin/framex-agents"), "--db", str(alias), "list"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_shutdown_waiting_submit_cannot_commit_after_lease_release(self):
        svc = self.open()
        from contextlib import contextmanager
        original = svc.connect
        @contextmanager
        def closing_connect():
            with original() as db:
                svc.closing.set()
                yield db
        with patch.object(svc, "connect", closing_connect):
            with self.assertRaisesRegex(Conflict, "shutting down"):
                self.submit()
        with original() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM service_messages").fetchone()[0], 0)

    def test_queued_skills_keep_the_admitted_version(self):
        with closing(database(self.path)) as db:
            skills.register(db, ROOT / "skills/file-inspection")
            skills.activate(db, "file-inspection", "1.0.0")
        self.config["alice"]["skills"] = ["file-inspection"]
        fixture = [first({"kind": "use_skill", "skill": "file-inspection"}),
                   {"kind": "stat", "path": "notes.txt"}, {"kind": "finish", "text": "Inspected"}]
        self.open({"Hello": fixture})
        accepted = self.submit(options={"skill_names": ["file-inspection"]})
        self.close()
        package = self.root / "new-skill"
        package.mkdir()
        desc = json.loads((ROOT / "skills/file-inspection/skill.json").read_text()) | {"version": "2.0.0"}
        (package / "skill.json").write_text(json.dumps(desc))
        (package / "GUIDE.md").write_text("NEW_VERSION_SENTINEL")
        with closing(database(self.path)) as db:
            skills.register(db, package)
            skills.activate(db, "file-inspection", "2.0.0")
        svc = self.open({"Hello": fixture})
        svc.work_once()
        state = self.status(accepted)
        self.assertEqual(state["workflow_status"], "completed")
        with svc.connect() as db:
            config = json.loads(db.execute("SELECT config FROM assistant_tasks WHERE task=?", (state["task"],)).fetchone()[0])
            self.assertEqual(config["skills"]["packages"][0]["descriptor"]["version"], "1.0.0")

    def test_uncertain_attempt_blocks_its_workspace(self):
        svc = self.open()
        parent = self.submit()
        claimed = svc.claim()
        task = claimed[1]
        with svc.connect() as db:
            with db:
                db.execute("INSERT INTO calls VALUES(?,?,?,NULL,?)", (task, "uncertain", json.dumps({"tool": "_praxis_write", "parameters": {"path": "partial.txt", "text": "maybe"}}), time.time()))
        self.close()
        svc = self.open()
        self.assertEqual(self.status(parent)["execution_status"], "needs_resolution")
        self.submit(key="same-workspace")
        self.assertFalse(svc.work_once())
        self.close()
        reply = self.root / "observed.json"
        reply.write_text(json.dumps({"ok": False, "error": "Operator confirmed no write occurred"}))
        result = subprocess.run([str(ROOT / "bin/framex-agents"), "--db", str(self.path), "resolve", task,
                                 "uncertain", "--reply", str(reply), "--reason", "Checked the actual workspace"], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        svc = self.open()
        self.assertEqual(self.status(parent)["execution_status"], "stopped")
        self.assertTrue(svc.work_once())

    def test_task_and_attempt_creation_are_atomic(self):
        svc = self.open()
        accepted = self.submit()
        import framex_agents.service as module
        original = module.create_assistant
        def fail_after_creation(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("simulated preparation failure")
        with patch("framex_agents.service.create_assistant", side_effect=fail_after_creation):
            self.assertFalse(svc.work_once())
        self.assertEqual(self.status(accepted)["execution_status"], "rejected")
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM service_attempts").fetchone()[0], 0)

    def test_invalid_service_scope_and_database_location(self):
        two = {"alice": self.config["alice"], "bob": dict(self.config["alice"])}
        with self.assertRaises(ValueError):  # one local user only
            Service(self.path, BINARY, two)
        with self.assertRaises(ValueError) as old:  # sign-in was removed
            Service(self.path, BINARY, {"alice": dict(self.config["alice"], token_env="PRAXIS_TOKEN")})
        self.assertIn("token_env", str(old.exception))
        with self.assertRaises(ValueError):
            Service(self.workspace / "state.sqlite", BINARY, self.config)

    def test_real_http_idempotence_and_status(self):
        svc = self.open()
        base = self.http()
        payload = {"idempotency_key": "http-one", "request": "Hello"}
        code, accepted = self.request(base, "/v1/messages", payload)
        self.assertEqual(code, 202)
        self.assertEqual(self.request(base, "/v1/messages", payload)[0], 200)
        self.assertEqual(self.request(base, "/v1/messages/" + "0" * 32)[0], 404)
        self.assertEqual(self.request(base, "/v1/status", headers={"Origin": "http://untrusted.test"})[0], 403)
        self.assertEqual(self.request(base, "/v1/status", headers={"Host": "untrusted.test"})[0], 403)
        svc.start()
        wait_for(lambda: self.status(accepted)["execution_status"] == "finished")
        code, state = self.request(base, "/v1/messages/" + accepted["message"])
        self.assertEqual((code, state["workflow_status"]), (200, "completed"))
        self.assertEqual(self.request(base, "/v1/conversations/" + accepted["conversation"])[1]["tail"], accepted["message"])

    def test_client_disconnect_does_not_cancel_accepted_message(self):
        svc = self.open()
        base = self.http()
        port = int(base.rsplit(":", 1)[1])
        payload = {"idempotency_key": "lost-ack", "request": "Hello"}
        body = json.dumps(payload).encode()
        raw = (f"POST /v1/messages HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body
        with socket.create_connection(("127.0.0.1", port), timeout=3) as connection:
            connection.sendall(raw)
            connection.shutdown(socket.SHUT_WR)
        def admitted():
            with svc.connect() as db:
                return db.execute("SELECT id FROM service_messages WHERE delivery_key='lost-ack'").fetchone()
        identifier = wait_for(admitted)[0]
        code, duplicate = self.request(base, "/v1/messages", payload)
        self.assertEqual(code, 200)
        self.assertEqual(duplicate["message"], identifier)
        svc.work_once()
        self.assertEqual(svc.status("alice", identifier)["execution_status"], "finished")

    def provider(self, proposals=None):
        received, release = threading.Event(), threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if not received.is_set():
                    received.set()
                    release.wait(12)
                if proposals is None:
                    proposal = first({"kind": "write", "path": "old.txt", "text": "Must not follow a stop"}, ["old.txt"])
                else:
                    context = json.loads(request["messages"][1]["content"])
                    proposal = proposals[context["request"]][context["step"] - 1]
                body = json.dumps({"done": True, "message": {"content": json.dumps(proposal)},
                                   "prompt_eval_count": 1, "eval_count": 1}).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.03})
        thread.start()
        def cleanup():
            release.set()
            http.shutdown()
            http.server_close()
            thread.join(timeout=3)
        self.addCleanup(cleanup)
        env = patch.dict(os.environ, {"FRAMEX_MODEL_PROVIDER": "ollama", "FRAMEX_MODEL": "scripted-local",
                                     "PRAXIS_MODEL_ADAPTER": "praxis-json-1",
                                     "FRAMEX_MODEL_ENDPOINT": f"http://127.0.0.1:{http.server_port}"})
        env.start()
        self.addCleanup(env.stop)
        return received, release

    def test_http_stop_during_model_call_keeps_uncertainty_and_prevents_next_effect(self):
        received, release = self.provider()
        self.service = Service(self.path, BINARY, self.config)
        svc = self.service
        base = self.http()
        _, accepted = self.request(base, "/v1/messages", {"idempotency_key": "active", "request": "Write old.txt", "options": {"allow_write": True}})
        svc.start()
        self.assertTrue(received.wait(8))
        start = time.monotonic()
        self.assertEqual(self.request(base, "/v1/messages/" + accepted["message"])[0], 200)
        self.assertEqual(self.request(base, "/v1/messages/" + accepted["message"] + "/stop", {})[0], 200)
        self.assertLess(time.monotonic() - start, 3)
        wait_for(lambda: self.status(accepted)["execution_status"] == "needs_resolution")
        release.set()
        state = self.status(accepted)
        self.assertEqual(state["uncertain_calls"][0]["tool"], "_praxis_plan")
        self.assertFalse((self.workspace / "old.txt").exists())
        with svc.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM calls WHERE task=?", (state["task"],)).fetchone()[0], 1)
            self.assertTrue(db.execute("SELECT 1 FROM events WHERE task=? AND kind='execution'", (state["task"],)).fetchone())

    def test_correction_queued_during_model_call_is_a_separate_immutable_task(self):
        proposals = {"Write old.txt": [first({"kind": "write", "path": "old.txt", "text": "Original"}, ["old.txt"]),
                                       {"kind": "finish", "text": "Original created"}],
                     "Now write new.txt": [first({"kind": "write", "path": "new.txt", "text": "Correction"}, ["new.txt"]),
                                            {"kind": "finish", "text": "Successor created"}]}
        received, release = self.provider(proposals)
        self.service = Service(self.path, BINARY, self.config)
        base = self.http()
        _, parent = self.request(base, "/v1/messages", {"idempotency_key": "original", "request": "Write old.txt", "options": {"allow_write": True}})
        self.service.start()
        self.assertTrue(received.wait(8))
        code, child = self.request(base, "/v1/messages", {"idempotency_key": "correction", "request": "Now write new.txt",
            "conversation": parent["conversation"], "after": parent["message"], "options": {"allow_write": True}})
        self.assertEqual(code, 202)
        self.assertEqual(self.status(child)["execution_status"], "queued")
        self.assertIsNone(self.status(child)["task"])
        release.set()
        def completed_child():
            value = self.status(child)
            return value if value["execution_status"] not in {"queued", "running"} else None
        try:
            state = wait_for(completed_child)
        except AssertionError:
            self.fail({"parent": self.status(parent), "child": self.status(child),
                       "worker_closed": self.service.closing.is_set()})
        self.assertEqual(state["execution_status"], "finished", state)
        self.assertEqual((self.workspace / "old.txt").read_text(), "Original")
        self.assertEqual((self.workspace / "new.txt").read_text(), "Correction")
        self.assertNotEqual(self.status(parent)["task"], self.status(child)["task"])

    def test_timeout_preserves_the_unacknowledged_call_without_retry(self):
        received, release = self.provider()
        self.service = Service(self.path, BINARY, self.config)
        accepted = self.submit("Write old.txt", options={"allow_write": True, "timeout": 1})
        self.service.start()
        self.assertTrue(received.wait(8))
        wait_for(lambda: self.status(accepted)["execution_status"] == "needs_resolution")
        release.set()
        state = self.status(accepted)
        self.assertEqual(state["workflow_status"], "execution_timeout")
        self.assertEqual(len(state["uncertain_calls"]), 1)
        self.assertFalse((self.workspace / "old.txt").exists())
        self.assertEqual(len(state["attempts"]), 1)

    @unittest.skipUnless(sys.platform.startswith("linux"), "physical process-death evidence is Linux-specific")
    def test_supervisor_sigkill_fences_orphan_and_never_retries_attempt(self):
        received, release = self.provider()
        config = self.root / "service.json"
        config.write_text(json.dumps(self.config))
        process = subprocess.Popen([str(ROOT / "bin/framex-agents"), "--db", str(self.path), "serve", "--config", str(config), "--port", "0"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        native_pid, native_start = None, None
        def cleanup():
            release.set()
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=5)
            if native_pid and Path(f"/proc/{native_pid}/stat").exists():
                current = Path(f"/proc/{native_pid}/stat").read_text().split()[21]
                if current == native_start:
                    try:
                        os.killpg(native_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        self.addCleanup(cleanup)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(timeout=8))
        line = process.stdout.readline()
        self.assertTrue(line, "Service did not publish its bound loopback address")
        base = json.loads(line)["url"]
        code, accepted = self.request(base, "/v1/messages", {"idempotency_key": "crash", "request": "Write old.txt", "options": {"allow_write": True}})
        self.assertEqual(code, 202)
        self.assertTrue(received.wait(8))
        with closing(database(self.path)) as db:
            native_pid = json.loads(db.execute("SELECT payload FROM events WHERE kind='process_started'").fetchone()[0])["pid"]
        native_start = Path(f"/proc/{native_pid}/stat").read_text().split()[21]
        process.kill()
        process.wait(timeout=5)
        with self.assertRaises(Conflict):
            Service(self.path, BINARY, self.config)
        release.set()
        def lease_released():
            with open(str(self.path) + ".lock", "a") as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return True
                except BlockingIOError:
                    return False
        wait_for(lease_released)
        self.service = Service(self.path, BINARY, self.config)
        state = self.status(accepted)
        self.assertIn(state["execution_status"], {"stopped", "needs_resolution"})
        self.assertFalse((self.workspace / "old.txt").exists())
        self.assertFalse(self.service.work_once())
        with self.service.connect() as db:
            tools = [json.loads(row[0])["tool"] for row in db.execute("SELECT request FROM calls")]
            self.assertEqual(tools, ["_praxis_plan"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM service_attempts").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
