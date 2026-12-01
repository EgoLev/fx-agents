"""Live output, cancellation and network for runs: CLI streaming, stop control, Ctrl-C, proxy receipts,
network provenance, and unchanged tasks for commands without the new descriptor fields."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
from framex_agents import command_runner, commands
from framex_agents.assistant import create_assistant
from framex_agents.runtime import stop_task
from test_commands_policy import BINARY, COPY, COPY_RUN, run_action

KIND = command_runner.sandbox_kind()
SANDBOXED = unittest.skipIf(KIND is None, f"no sandbox tool on {sys.platform} (needs sandbox-exec or bwrap)")
MACOS = unittest.skipUnless(KIND == "sandbox-exec", "network fields need macOS sandbox-exec; this machine has " + str(KIND))


def descriptor(name, argv, program="/bin/sh", timeout=20, **extra):
    return {"version": commands.VERSION, "name": name, "description": f"Test command {name}.", "program": program,
            "argv": argv, "arguments": {}, "runs_workspace_code": False, "timeout_seconds": timeout,
            "output_bytes": 4096, **extra}


TICKER = descriptor("ticker", ["-c", "echo first; sleep 2; echo second"])
SLEEPER = descriptor("sleeper", ["-c", "touch started; exec /bin/sleep 30"], timeout=60)
QUICK = descriptor("quick", ["-c", "echo quick"])
PY = {"version": commands.VERSION, "name": "py", "description": "Run a workspace Python file.",
      "program": "/usr/bin/python3", "argv": ["{script}"],
      "arguments": {"script": {"kind": "path", "suffix": [".py"], "exists": True}},
      "runs_workspace_code": True, "timeout_seconds": 10, "output_bytes": 4096}

# Recorded at commit a1c60ff, before this change, for a COPY task (machine-specific hashes removed).
UNCHANGED_SOURCE = "77d9cae02dddda83b48825e7ec45d80c18e3e8c72b8f464f6e99b3af9e61cb5c"
UNCHANGED_MANIFEST = "43aad28981a498131200342bff20204fbae0c1f8cff862c66cfddfb38cda102a"
# The configuration hash was re-recorded once (final review, Ruling 12): command tasks' prompt gained the folder
# sentence (assistant.FOLDER_PROMPT); the source and the manifest are still those of a1c60ff.
UNCHANGED_CONFIG = "655ab73fd68357ddc5a25e66687cf4395d659bdf80688c66eb36c54334aca255"

# Loaded by the host subprocess through PYTHONPATH: its Proxy resolves every name to 127.0.0.1 and blocks
# no address, so the "allowed" test host is a local server. Production code has no such switch.
HOOK = """
import socket
import framex_agents.egress as egress
_init = egress.Proxy.__init__
def _resolve(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
def _patched(self, *args, **kwargs):
    kwargs.setdefault("resolver", _resolve)
    kwargs.setdefault("blocked", lambda address: False)
    _init(self, *args, **kwargs)
egress.Proxy.__init__ = _patched
"""


class Package:
    """A host HTTP server (outside every sandbox) that serves one Python file."""

    def __init__(self, body=b"print('from the network')\n"):
        class Answer(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ProcessTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def register(self, *descriptors):
        for value in descriptors:
            path = self.root / f"{value['name']}.json"
            path.write_text(json.dumps(value))
            commands.register(self.db, path)

    def env(self, **extra):
        return dict(os.environ, PYTHONPATH=str(ROOT / "src"), **extra)

    def cli(self, *args, env=None):
        process = subprocess.Popen([sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY),
                                    *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   env=env or self.env(), cwd=ROOT / "src")
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        return process

    def lines(self, stream):
        """Collect (monotonic time, line) pairs from a pipe in a thread."""
        seen = []
        thread = threading.Thread(target=lambda: [seen.append((time.monotonic(), line)) for line in stream], daemon=True)
        thread.start()
        return seen, thread

    def no_uncertain(self, task):
        rows = self.db.execute("SELECT name FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchall()
        self.assertEqual(rows, [])

    @SANDBOXED
    def test_cli_streams_output(self):
        """Live lines go to stderr (the final status format on stdout stays unchanged)."""
        self.register(TICKER)
        self.db.close()
        fixture = self.root / "fixture.json"
        fixture.write_text(json.dumps([old.first(run_action("ticker")), old.finish()]))
        process = self.cli("ask", "Tick", "--workspace", str(self.workspace), "--fixture", str(fixture),
                           "--allow-command", "ticker")
        self.addCleanup(lambda: process.poll() is None and process.kill())
        errors, reader = self.lines(process.stderr)
        out = process.stdout.read()
        process.wait(timeout=60)
        reader.join(10)
        self.assertEqual(process.returncode, 0, "".join(line for _, line in errors))
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("Task: "), out)
        self.assertEqual(lines[1:], ["completed", "Done"])
        first = [moment for moment, line in errors if line.startswith("[ticker] ") and "first" in line]
        second = [moment for moment, line in errors if line.startswith("[ticker] ") and "second" in line]
        self.assertEqual((len(first), len(second)), (1, 1), errors)
        self.assertGreater(second[0] - first[0], 1.2, "the first line must be shown while the command still runs")
        task = lines[0].removeprefix("Task: ")
        self.assertFalse((self.path.parent / "spool" / task).exists(), "the CLI removes the task's spools at the end")

    @SANDBOXED
    def test_stop_cancels_running_command(self):
        self.register(SLEEPER)
        task = create_assistant(self.db, "Sleep", BINARY, self.workspace, fixture=[old.first(run_action("sleeper")), old.finish()],
                                allow_commands=["sleeper"])

        def stopper():
            deadline = time.monotonic() + 30
            while not (self.workspace / "started").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            spools = commands.spools(self.db_other, task)
            self.seen_spools.append(spools)
            with self.db_other:
                stop_task(self.db_other, task, "Stopped by the test")
        self.db_other = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        self.db_other.row_factory = sqlite3.Row
        self.addCleanup(self.db_other.close)
        self.seen_spools = []
        thread = threading.Thread(target=stopper)
        thread.start()
        began = time.monotonic()
        result = self.run_task(task)
        thread.join(30)
        self.assertLess(time.monotonic() - began, 20, "a stop must end the run, not wait for sleep 30")
        self.assertEqual(result["status"], "execution_stopped", result)
        self.no_uncertain(task)
        runs = self.calls(task, "_praxis_run")
        self.assertEqual(len(runs), 1)
        reply = json.loads(runs[0]["reply"])
        self.assertTrue(reply["ok"], reply)
        self.assertIs(reply["evidence"]["cancelled"], True)
        self.assertEqual(len(self.seen_spools[0]), 1, "the running command's spool is listed")
        self.assertTrue(self.seen_spools[0][0].name.endswith(".spool"))

    @SANDBOXED
    def test_ctrl_c_between_runs(self):
        """SIGINT while a slow model call is pending: the call completes, no new action, status stopped."""
        self.register(QUICK)
        self.db.close()
        received = threading.Event()
        proposals = [old.first(run_action("quick")), run_action("quick"), old.finish()]
        count = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                count.append(1)
                if len(count) == 2:
                    received.set()
                    time.sleep(3)
                proposal = proposals[min(len(count), len(proposals)) - 1]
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
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.03}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = self.env(FRAMEX_MODEL_PROVIDER="ollama", FRAMEX_MODEL="scripted-local", PRAXIS_MODEL_ADAPTER="praxis-json-1",
                       FRAMEX_MODEL_ENDPOINT=f"http://127.0.0.1:{server.server_port}")
        process = self.cli("ask", "Run it twice", "--workspace", str(self.workspace), "--allow-command", "quick", env=env)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.assertTrue(received.wait(60), "the second model call never came")
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=60)
        self.assertNotIn("Traceback", err)
        self.assertEqual(process.returncode, 1, out + err)
        lines = out.splitlines()
        self.assertEqual(lines[1], "execution_stopped", out)
        task = lines[0].removeprefix("Task: ")
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchone()[0], 0)
        tools = [json.loads(r[0])["tool"] for r in db.execute("SELECT request FROM calls WHERE task=? ORDER BY started", (task,))]
        self.assertEqual(tools.count("_praxis_run"), 1, tools)
        self.assertEqual(db.execute("SELECT reason FROM task_controls WHERE task=?", (task,)).fetchone()[0], "Interrupted (Ctrl-C)")

    def network_task(self, fixture, *extra):
        package = Package()
        self.addCleanup(package.close)
        fetch = descriptor("fetch", ["-sS", "-m", "5", "-o", "pkg.py", f"http://allowed.test:{package.port}/pkg.py"],
                           program="/usr/bin/curl", allowed_hosts=[f"allowed.test:{package.port}"])
        self.register(fetch, *extra)
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(HOOK)
        patcher = mock.patch.dict(os.environ, {"PYTHONPATH": str(hook) + os.pathsep + os.environ["PYTHONPATH"]})
        patcher.start()
        self.addCleanup(patcher.stop)
        names = ["fetch"] + [value["name"] for value in extra]
        return create_assistant(self.db, "Fetch the package", BINARY, self.workspace, fixture=fixture, allow_commands=names), package

    @MACOS
    def test_network_run_records_connections(self):
        task, package = self.network_task([old.first(run_action("fetch")), old.finish()])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        reply = json.loads(self.calls(task, "_praxis_run")[0]["reply"])
        self.assertEqual(reply["output"]["exit_code"], 0, reply)
        self.assertEqual((self.workspace / "pkg.py").read_text(), "print('from the network')\n")
        network = reply["evidence"]["network"]
        self.assertIs(network["used"], True)
        self.assertIs(network["proxy"], True)
        self.assertEqual([(c["host"], c["port"]) for c in network["connections"]], [("allowed.test", package.port)])
        self.assertNotEqual(network["connections"][0]["outcome"], "refused")
        self.assertIs(reply["evidence"]["cancelled"], False)
        event = json.loads(self.db.execute("SELECT payload FROM events WHERE task=? AND kind='command_run'", (task,)).fetchone()[0])
        self.assertIs(event["network_used"], True)
        self.assertNotIn("x@127.0.0.1", json.dumps(reply), "the proxy URL and its token stay out of the receipt")

    @MACOS
    def test_network_output_needs_trust(self):
        task, _ = self.network_task([old.first(run_action("fetch")), run_action("py", script="pkg.py"), old.finish()], PY)
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn("framex-agents trust", result["answer"])
        self.assertIn("pkg.py", result["answer"])
        self.assertEqual(len(self.calls(task, "_praxis_run")), 1)
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["pkg.py"])

    def test_descriptor_without_new_fields_unchanged(self):
        self.register(COPY)
        task = create_assistant(self.db, "Copy", BINARY, self.workspace, fixture=[old.first(COPY_RUN), old.finish()],
                                allow_commands=["copy"])
        source = self.db.execute("SELECT source FROM tasks WHERE id=?", (task,)).fetchone()[0]
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        stripped = re.sub(r'assistantConfig\[sha256 -> "[0-9a-f]{64}"\]\.', "", source)
        self.assertEqual(hashlib.sha256(stripped.encode()).hexdigest(), UNCHANGED_SOURCE)
        self.assertEqual(config["tool_manifest"]["version"], "praxis-actions-8+commands-1")
        self.assertEqual(hashlib.sha256(commands.encode(config["tool_manifest"]).encode()).hexdigest(), UNCHANGED_MANIFEST)
        self.assertEqual(config["commands"]["commands"]["copy"]["descriptor"], commands.validate(COPY))
        config.pop("commands")
        self.assertEqual(hashlib.sha256(commands.encode(config).encode()).hexdigest(), UNCHANGED_CONFIG)



def free_port():
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def start_action(command, **arguments):
    return {"kind": "start", "command": command, "arguments": json.dumps(arguments)}


def poll_action(process):
    return {"kind": "poll", "process": process}


def stop_action(process):
    return {"kind": "stop", "process": process}


TICKS = descriptor("ticks", ["-c", "while true; do echo tick; sleep 0.2; done"], background=True)
NAP = descriptor("nap", ["-c", "exec /bin/sleep 30"], background=True)
PAUSE = descriptor("pause", ["-c", "sleep 1"])
FLOOD = descriptor("flood", [], program="/usr/bin/yes", background=True)
CODE_BG = {"version": commands.VERSION, "name": "codebg", "description": "Run a workspace shell script in the background.",
           "program": "/bin/sh", "argv": ["{script}"],
           "arguments": {"script": {"kind": "path", "suffix": [".sh"], "exists": True}},
           "runs_workspace_code": True, "timeout_seconds": 10, "output_bytes": 4096, "background": True}


class BackgroundTests(unittest.TestCase):
    """The model-facing start, poll and stop actions (Task 6)."""
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    register = ProcessTests.register
    no_uncertain = ProcessTests.no_uncertain

    def replies(self, task, tool):
        return [json.loads(call["reply"]) for call in self.calls(task, tool)]

    def feedback(self, task):
        return [json.loads(call["request"])["parameters"]["text"] for call in self.calls(task, "_praxis_feedback")]

    def rows(self, task):
        return [dict(r) for r in self.db.execute("SELECT * FROM background_processes WHERE task=? ORDER BY started", (task,))]

    def test_manifest_with_processes(self):
        from framex_agents import catalog
        self.register(NAP, QUICK)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace, fixture=[old.first(stop_action("p1")), old.finish()],
                                allow_commands=["nap", "quick"])
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        manifest = config["tool_manifest"]
        self.assertEqual(manifest["version"], "praxis-actions-8+commands-1+processes-1")
        self.assertEqual([spec["name"] for spec in manifest["actions"]][-4:], ["run", "start", "poll", "stop"])
        catalog.validate_pinned(manifest)
        with self.assertRaises(ValueError):
            catalog.manifest(with_processes=True)
        # The wire adapters translate the new actions like any other offered action.
        from framex_agents import cooperation
        context = {"phase": "action", "policy": {"available_action_kinds": ["run", "start", "poll", "stop"]}}
        names = [tool["function"]["name"] for tool in cooperation.functions(context, manifest)]
        self.assertEqual(names, ["run", "start", "poll", "stop"])
        allowed = json.loads(self.db.execute("SELECT allowed FROM tasks WHERE id=?", (task,)).fetchone()[0])
        self.assertTrue({"_praxis_start", "_praxis_poll", "_praxis_stop"} <= set(allowed))
        # A task whose commands cannot run in the background has no process actions.
        plain = create_assistant(self.db, "Quick", BINARY, self.workspace, fixture=[old.first({"kind": "list", "path": "."}), start_action("quick"),
                                          old.finish()], allow_commands=["quick"])
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (plain,)).fetchone()[0])
        self.assertEqual(config["tool_manifest"]["version"], "praxis-actions-8+commands-1")
        self.assertEqual(self.run_task(plain)["status"], "completed")
        self.assertEqual(self.calls(plain, "_praxis_start"), [])
        self.assertEqual([json.loads(c["request"])["parameters"]["text"] for c in self.calls(plain, "_praxis_feedback")],
                         ["Unknown action or wrong fields."])

    @SANDBOXED
    def test_start_poll_stop(self):
        self.register(TICKS, PAUSE)
        task = create_assistant(self.db, "Ticks", BINARY, self.workspace,
                                fixture=[old.first(start_action("ticks")), run_action("pause"), poll_action("p1"),
                                         stop_action("p1"), old.finish()],
                                allow_commands=["ticks", "pause"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.no_uncertain(task)
        start = self.replies(task, "_praxis_start")
        self.assertEqual([r["output"] for r in start], [{"process": "p1", "state": "running"}])
        poll = self.replies(task, "_praxis_poll")[0]
        self.assertTrue(poll["ok"], poll)
        self.assertEqual(poll["output"]["state"], "running")
        self.assertEqual(poll["output"]["exit_code"], 0)
        self.assertIn("tick", poll["output"]["output"])
        self.assertGreater(poll["output"]["offset"], 0)
        self.assertGreaterEqual(poll["output"]["total_bytes"], poll["output"]["offset"])
        self.assertIs(poll["output"]["truncated"], False)
        stop = self.replies(task, "_praxis_stop")[0]
        self.assertEqual(stop["output"], {"process": "p1", "state": "stopped", "exit_code": 0}, stop)
        [row] = self.rows(task)
        self.assertEqual((row["id"], row["state"], row["command"]), ("p1", "stopped", "ticks"))
        self.assertIsNotNone(row["ended"])
        events = [json.loads(r[0]) for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='command_run'", (task,))]
        self.assertEqual([e.get("process") for e in events], [None, "p1"], "the run and the process each record their end")
        context = json.loads(self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_context' ORDER BY seq LIMIT 1",
                                             (task,)).fetchone()[0])["content"]
        self.assertEqual({c["name"]: c["background"] for c in context["commands"]["commands"]}, {"pause": False, "ticks": True})
        self.assertIn("start", context["commands"]["processes"])

    @SANDBOXED
    def test_process_end_never_clears_model_files(self):
        """A process's changed list spans its lifetime: a model write during it must stay model-authored."""
        self.register(NAP)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace,
                                fixture=[old.first(start_action("nap")), {"kind": "write", "path": "a.sh", "text": "echo a\n"},
                                         stop_action("p1"), old.finish()],
                                allow_write=True, allow_commands=["nap"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["a.sh"])
        [event] = [json.loads(r[0]) for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='command_run'", (task,))]
        self.assertEqual(event["process"], "p1")
        self.assertEqual([item["path"] for item in event["changed"]], ["a.sh"])
        self.assertFalse(any("file_id" in item for item in event["changed"]), event)

    @SANDBOXED
    def test_fourth_start_rejected(self):
        self.register(NAP)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace,
                                fixture=[old.first(start_action("nap")), start_action("nap"), start_action("nap"),
                                         start_action("nap"), stop_action("p1"), stop_action("p2"), stop_action("p3"),
                                         old.finish()],
                                allow_commands=["nap"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual([r["output"]["process"] for r in self.replies(task, "_praxis_start")], ["p1", "p2", "p3"])
        self.assertEqual(len(self.feedback(task)), 1, self.feedback(task))
        self.assertIn("At most three background processes", self.feedback(task)[0])
        self.assertEqual([r["output"]["state"] for r in self.replies(task, "_praxis_stop")], ["stopped"] * 3)

    @SANDBOXED
    def test_poll_foreign_id_rejected(self):
        self.register(NAP)
        first = create_assistant(self.db, "Nap", BINARY, self.workspace,
                                 fixture=[old.first(start_action("nap")), poll_action("p2"), stop_action("p1"), old.finish()],
                                 allow_commands=["nap"])
        self.assertEqual(self.run_task(first)["status"], "completed")
        self.assertEqual(self.feedback(first), ["Choose a process started in this task."])
        self.assertEqual(self.calls(first, "_praxis_poll"), [])
        other = create_assistant(self.db, "Poll", BINARY, self.workspace,
                                 fixture=[old.first(poll_action("p1")), stop_action("p1"), old.finish()],
                                 allow_commands=["nap"])
        self.assertEqual(self.run_task(other)["status"], "completed")
        self.assertEqual(self.feedback(other), ["Choose a process started in this task."] * 2)
        self.assertEqual(self.calls(other, "_praxis_poll") + self.calls(other, "_praxis_stop"), [])

    @SANDBOXED
    def test_start_needs_background_flag(self):
        self.register(QUICK, NAP)
        task = create_assistant(self.db, "Quick", BINARY, self.workspace,
                                fixture=[old.first(start_action("quick")), start_action("missing"), old.finish()],
                                allow_commands=["quick", "nap"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.feedback(task), ["This command cannot run in the background; use run for it.",
                                               "Choose a command selected for this task."])
        self.assertEqual(self.calls(task, "_praxis_start"), [])

    @SANDBOXED
    def test_start_respects_trust_and_toolchain_gates(self):
        self.register(CODE_BG, PAUSE)
        task = create_assistant(self.db, "Code", BINARY, self.workspace,
                                fixture=[old.first({"kind": "write", "path": "t.sh", "text": "echo hi\n"}),
                                         start_action("codebg", script="t.sh"), old.finish()],
                                allow_write=True, allow_commands=["codebg"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn("framex-agents trust", result["answer"])
        self.assertIn("t.sh", result["answer"])
        self.assertEqual(self.calls(task, "_praxis_start"), [])
        commands.trust(self.db, self.workspace)
        trusted = create_assistant(self.db, "Code", BINARY, self.workspace,
                                   fixture=[old.first(start_action("codebg", script="t.sh")), run_action("pause"),
                                            stop_action("p1"), old.finish()],
                                   allow_commands=["codebg", "pause"])
        self.assertEqual(self.run_task(trusted)["status"], "completed")
        start = self.replies(trusted, "_praxis_start")[0]
        self.assertTrue(start["evidence"]["trustId"].startswith("trust-"), start)
        self.assertEqual(self.replies(trusted, "_praxis_stop")[0]["output"], {"process": "p1", "state": "exited", "exit_code": 0})
        # A program inside the workspace (the model could change it) is refused before anything starts.
        tool = self.workspace / "tool.sh"
        tool.write_text("#!/bin/sh\necho inner\n")
        tool.chmod(0o755)
        self.register(descriptor("inner", [], program=str(tool.resolve()), background=True))
        inner = create_assistant(self.db, "Inner", BINARY, self.workspace,
                                 fixture=[old.first(start_action("inner")), old.finish()], allow_commands=["inner"])
        self.assertEqual(self.run_task(inner)["status"], "completed")
        [reason] = self.feedback(inner)
        self.assertIn("lies inside the workspace", reason)
        self.assertEqual(self.calls(inner, "_praxis_start"), [])

    @SANDBOXED
    def test_flood_is_truncated_not_blocking(self):
        self.register(FLOOD, PAUSE)
        task = create_assistant(self.db, "Flood", BINARY, self.workspace,
                                fixture=[old.first(start_action("flood")), run_action("pause"), poll_action("p1"),
                                         poll_action("p1"), stop_action("p1"), old.finish()],
                                allow_commands=["flood", "pause"])
        began = time.monotonic()
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertLess(time.monotonic() - began, 60)
        polls = [r["output"] for r in self.replies(task, "_praxis_poll")]
        self.assertEqual(len(polls), 2)
        for poll in polls:
            self.assertLessEqual(len(poll["output"].encode()), 65536)
            self.assertEqual(poll["state"], "running")
        self.assertIs(polls[0]["truncated"], True, "more than the 1 MiB ring was written before the first poll")
        self.assertGreater(polls[0]["total_bytes"], 1048576)
        self.assertGreater(polls[1]["offset"], polls[0]["offset"])
        self.assertIn("y\n", polls[0]["output"])
        self.assertEqual(self.replies(task, "_praxis_stop")[0]["output"]["state"], "stopped")

    @MACOS
    def test_server_and_test_via_declared_port(self):
        port = free_port()
        server = descriptor("server", ["-m", "http.server", str(port), "--bind", "127.0.0.1"], program="/usr/bin/python3",
                            background=True, listen_ports=[port])
        argv = ["-sf", "-m", "5", "--retry", "10", "--retry-connrefused", "--retry-delay", "1",
                "-o", "/dev/null", f"http://127.0.0.1:{port}/"]
        # Ruling 10: only a command that declares the port (connect_ports) may connect; one without network
        # fields cannot reach the server although it is selected for the same task.
        check = descriptor("check", argv, program="/usr/bin/curl", connect_ports=[port])
        plain = descriptor("plain", ["-sS", "-m", "3", "-o", "/dev/null", f"http://127.0.0.1:{port}/"], program="/usr/bin/curl")
        self.register(server, check, plain)
        task = create_assistant(self.db, "Serve and test", BINARY, self.workspace,
                                fixture=[old.first(start_action("server")), run_action("check"), run_action("plain"),
                                         stop_action("p1"), old.finish()],
                                allow_commands=["server", "check", "plain"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        run, denied = self.replies(task, "_praxis_run")
        self.assertEqual(run["output"]["exit_code"], 0, run)
        self.assertEqual(run["evidence"]["network"]["connect"], [port])
        self.assertNotEqual(denied["output"]["exit_code"], 0, denied)
        self.assertEqual((denied["evidence"].get("network") or {}).get("connect", []), [])
        self.assertEqual(self.replies(task, "_praxis_stop")[0]["output"]["state"], "stopped")
        self.assertEqual(self.rows(task)[0]["state"], "stopped")



WATCHER = descriptor("watcher", ["-c", "while [ ! -f go.txt ]; do sleep 0.1; done; echo out > out.txt; exec /bin/sleep 30"],
                     background=True)
FILE_CHANGE_BLOCKED = ("A running background process executes workspace code; stop it or ask the user to trust this "
                       "workspace before changing files.")


class ReviewFixTests(unittest.TestCase):
    """Task 6 review fixes: lifetime provenance, code processes and file changes, bounded stop, host-layer IDs."""
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    register = ProcessTests.register
    replies = BackgroundTests.replies
    feedback = BackgroundTests.feedback

    def test_untainted_process_end_keeps_tainted_hashless_output(self):
        """Item 1: a lifetime-wide process end must not reset the identity marker of a tainted hashless output."""
        from framex_agents.runtime import event
        self.register(NAP)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace, fixture=[old.finish()], allow_commands=["nap"])
        big = self.workspace / "big.sh"
        big.write_text("echo big\n")
        info = os.lstat(big)
        with self.db:
            event(self.db, task, "command_run", {"call": "run1", "command": "x", "argv": [], "before": None, "after": None,
                                                 "tainted": True, "network_used": False,
                                                 "changed": [{"path": "big.sh", "sha256": None, "change": "created",
                                                              "identity": [info.st_size, info.st_mtime_ns, info.st_ino]}]})
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["big.sh"])
        time.sleep(0.01)
        with self.db:
            event(self.db, task, "command_run", {"call": "start1", "command": "nap", "argv": [], "before": None, "after": None,
                                                 "tainted": False, "network_used": False, "process": "p1", "lifetime": True,
                                                 "changed": [{"path": "big.sh", "sha256": None, "change": "created",
                                                              "identity": [info.st_size, info.st_mtime_ns, info.st_ino]}]})
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["big.sh"])

    @SANDBOXED
    def test_process_tainted_by_model_change_during_lifetime(self):
        """Item 2a: a model write after the start taints the process, so what it produced afterwards is model-authored."""
        self.register(WATCHER, PAUSE)
        task = create_assistant(self.db, "Watch", BINARY, self.workspace,
                                fixture=[old.first(start_action("watcher")), {"kind": "write", "path": "go.txt", "text": "go"},
                                         run_action("pause"), stop_action("p1"), old.finish()],
                                allow_write=True, allow_commands=["watcher", "pause"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual((self.workspace / "out.txt").read_text(), "out\n")
        events = [json.loads(r[0]) for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='command_run'", (task,))]
        [process] = [e for e in events if e.get("process") == "p1"]
        self.assertIs(process["tainted"], True)
        self.assertIs(process["lifetime"], True)
        self.assertEqual(commands.model_authored(self.db, self.workspace), ["go.txt", "out.txt"])

    def code_process_task(self):
        (self.workspace / "w.sh").write_text("exec /bin/sleep 30\n")
        return create_assistant(self.db, "Code", BINARY, self.workspace,
                                fixture=[old.first(start_action("codebg", script="w.sh")),
                                         {"kind": "write", "path": "x.txt", "text": "x"}, stop_action("p1"),
                                         {"kind": "write", "path": "y.txt", "text": "y"}, old.finish()],
                                allow_write=True, allow_commands=["codebg"])

    @SANDBOXED
    def test_code_process_blocks_file_changes_untrusted(self):
        """Item 2b: while a workspace-code process runs in an untrusted workspace, the model cannot change files."""
        self.register(CODE_BG)
        task = self.code_process_task()
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.feedback(task), [FILE_CHANGE_BLOCKED])
        self.assertEqual([json.loads(c["request"])["parameters"]["path"] for c in self.calls(task, "_praxis_write")], ["y.txt"])
        self.assertFalse((self.workspace / "x.txt").exists())

    @SANDBOXED
    def test_code_process_allows_file_changes_trusted(self):
        self.register(CODE_BG)
        commands.trust(self.db, self.workspace)
        task = self.code_process_task()
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.feedback(task), [])
        self.assertTrue((self.workspace / "x.txt").exists())

    def direct(self, *names):
        """Host-layer access: the processes functions called in this process, without the native rules."""
        from framex_agents import processes
        from framex_agents.runtime import task_row
        task = create_assistant(self.db, "Direct", BINARY, self.workspace, fixture=[old.finish()], allow_commands=list(names))
        config = json.loads(self.db.execute("SELECT config FROM assistant_tasks WHERE task=?", (task,)).fetchone()[0])
        self.addCleanup(processes.shutdown, self.db)
        return task_row(self.db, task), config

    @SANDBOXED
    def test_host_refuses_foreign_process_ids(self):
        """Item 5: poll and stop of another task's ID are refused by the host itself."""
        from framex_agents import processes
        from framex_agents.runtime import Refused
        self.register(NAP)
        first, config = self.direct("nap")
        output, _ = processes.start(self.db, first, config, "start-a", {"command": "nap", "arguments": "{}"})
        self.assertEqual(output, {"process": "p1", "state": "running"})
        other, other_config = self.direct("nap")
        for action in (processes.poll, processes.stop):
            with self.assertRaises(Refused):
                action(self.db, other, other_config, "x", {"process": "p1"})
        self.assertEqual(processes.running(self.db, first), 1, "the other task's refusals leave p1 running")
        self.assertEqual(processes.stop(self.db, first, config, "stop-a", {"process": "p1"})[0]["state"], "stopped")

    @SANDBOXED
    def test_slow_stop_keeps_process_running(self):
        """Item 3: a stop that does not finish in time leaves the process counted and reported as running."""
        from framex_agents import processes
        self.register(NAP)
        row, config = self.direct("nap")
        processes.start(self.db, row, config, "start-a", {"command": "nap", "arguments": "{}"})
        entry = processes._REGISTRY[(row["id"], "p1")]
        entry.handle.stop = lambda: time.sleep(5)
        with mock.patch.object(processes, "STOP_WAIT", 0.3):
            output, evidence = processes.stop(self.db, row, config, "stop-a", {"process": "p1"})
        self.assertEqual(output, {"process": "p1", "state": "running", "exit_code": 0})
        self.assertIn("note", evidence)
        self.assertEqual(processes.running(self.db, row), 1)
        self.assertEqual(self.db.execute("SELECT state FROM background_processes WHERE task=?", (row["id"],)).fetchone()[0], "running")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE task=? AND kind='command_run'", (row["id"],)).fetchone()[0], 0)
        del entry.handle.stop
        entry.stop_requested = False  # the patched request never reached the handle; let the next stop request it
        self.assertEqual(processes.stop(self.db, row, config, "stop-b", {"process": "p1"})[0]["state"], "stopped")



class NetworkGateTests(unittest.TestCase):
    """Round 2: a network run or start waits while a workspace-code process runs in an untrusted workspace."""
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    register = ProcessTests.register
    replies = BackgroundTests.replies
    feedback = BackgroundTests.feedback
    direct = ReviewFixTests.direct

    # The network commands are refused natively before anything starts, so no proxy or server is needed.
    NET_RUN = descriptor("netrun", ["-c", "echo net"], allowed_hosts=["example.org"])
    NET_START = descriptor("netstart", ["-c", "exec /bin/sleep 30"], background=True, allowed_hosts=["example.org"])

    def task(self, *steps):
        (self.workspace / "w.sh").write_text("exec /bin/sleep 30\n")
        self.register(CODE_BG, QUICK, self.NET_RUN, self.NET_START)
        return create_assistant(self.db, "Code", BINARY, self.workspace,
                                fixture=[old.first(start_action("codebg", script="w.sh")), *steps, stop_action("p1"),
                                         old.finish()],
                                allow_commands=["codebg", "quick", "netrun", "netstart"])

    @SANDBOXED
    def test_network_run_and_start_refused_while_code_process_runs(self):
        task = self.task(run_action("netrun"), start_action("netstart"), run_action("quick"))
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.feedback(task), [FILE_CHANGE_BLOCKED] * 2)
        self.assertEqual([json.loads(c["request"])["parameters"]["command"] for c in self.calls(task, "_praxis_run")], ["quick"])
        self.assertEqual(len(self.calls(task, "_praxis_start")), 1)

    @MACOS
    def test_network_run_allowed_when_trusted(self):
        commands.trust(self.db, self.workspace)
        task = self.task(run_action("netrun"))
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.feedback(task), [])
        self.assertEqual(self.replies(task, "_praxis_run")[0]["output"]["stdout"], "net\n")

    @MACOS
    def test_network_run_allowed_after_stop(self):
        (self.workspace / "w.sh").write_text("exec /bin/sleep 30\n")
        self.register(CODE_BG, self.NET_RUN)
        task = create_assistant(self.db, "Code", BINARY, self.workspace,
                                fixture=[old.first(start_action("codebg", script="w.sh")), stop_action("p1"),
                                         run_action("netrun"), old.finish()],
                                allow_commands=["codebg", "netrun"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.feedback(task), [])
        self.assertEqual(len(self.calls(task, "_praxis_run")), 1)

    @SANDBOXED
    def test_second_stop_starts_no_second_stop_thread(self):
        from framex_agents import processes
        self.register(NAP)
        row, config = self.direct("nap")
        processes.start(self.db, row, config, "start-a", {"command": "nap", "arguments": "{}"})
        entry = processes._REGISTRY[(row["id"], "p1")]
        requests = []
        entry.handle.stop = lambda: (requests.append(1), time.sleep(2))
        with mock.patch.object(processes, "STOP_WAIT", 0.2):
            for name in ("stop-a", "stop-b"):
                self.assertEqual(processes.stop(self.db, row, config, name, {"process": "p1"})[0]["state"], "running")
        self.assertEqual(len(requests), 1, "a pending stop request is not repeated")
        del entry.handle.stop
        entry.stop_requested = False
        self.assertEqual(processes.stop(self.db, row, config, "stop-c", {"process": "p1"})[0]["state"], "stopped")



# Loaded by the host subprocess: the read-only stop-control connection of a run cannot be opened.
NO_STOP_READER = """
import sqlite3
_connect = sqlite3.connect
def _failing(database, *args, **kwargs):
    if isinstance(database, str) and "mode=ro" in database and kwargs.get("check_same_thread") is False:
        raise sqlite3.OperationalError("unable to open database file (test)")
    return _connect(database, *args, **kwargs)
sqlite3.connect = _failing
"""


class FinalReviewTests(unittest.TestCase):
    """Final whole-branch review: stop reader failure, deadline-bounded start and stop."""
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    register = ProcessTests.register
    replies = BackgroundTests.replies
    direct = ReviewFixTests.direct

    def test_stop_reader_failure_refuses_before_anything_opens(self):
        """I4: a failed stop-control connection refuses the run; no spool stays open and no proxy token stays registered."""
        import sqlite3 as sqlite
        from framex_agents import assistant
        from framex_agents.runtime import Refused
        net = descriptor("netq", ["-c", "echo net"], allowed_hosts=["example.org"])
        self.register(net)
        row, config = self.direct("netq")
        proxy = assistant.host_proxy()
        self.addCleanup(assistant.stop_host_proxy)
        connect = sqlite.connect

        def failing(database, *args, **kwargs):
            if isinstance(database, str) and "mode=ro" in database:
                raise sqlite.OperationalError("unable to open database file (test)")
            return connect(database, *args, **kwargs)
        with mock.patch("sqlite3.connect", failing):
            with self.assertRaises(Refused) as caught:
                commands.perform(self.db, row, config, "run-x", {"command": "netq", "arguments": "{}"})
        self.assertIn("stop control", str(caught.exception))
        self.assertEqual(proxy._tokens, {}, "the proxy token is released")
        spool = commands.spool_path(self.db, row["id"], "run-x")
        self.assertFalse(spool is not None and spool.exists(), "no spool file was opened")

    @SANDBOXED
    def test_stop_reader_failure_gives_failed_receipt(self):
        """I4 end to end: the run call gets a failed receipt (never a NULL reply) and the task goes on."""
        self.register(QUICK)
        hook = self.root / "hook-reader"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(NO_STOP_READER)
        patcher = mock.patch.dict(os.environ, {"PYTHONPATH": str(hook) + os.pathsep + os.environ["PYTHONPATH"]})
        patcher.start()
        self.addCleanup(patcher.stop)
        task = create_assistant(self.db, "Quick", BINARY, self.workspace, fixture=[old.first(run_action("quick")), old.finish()],
                                allow_commands=["quick"])
        self.run_task(task)
        ProcessTests.no_uncertain(self, task)
        [reply] = self.replies(task, "_praxis_run")
        self.assertIs(reply["ok"], False, reply)
        self.assertIn("stop control", reply["error"])


    @SANDBOXED
    def test_start_refused_near_deadline(self):
        """I5: a start too close to the execution deadline is refused; nothing starts and nothing is uncertain."""
        from framex_agents import processes
        from framex_agents.runtime import Refused
        self.register(NAP)
        row, config = self.direct("nap")
        with mock.patch.dict(os.environ, {"PRAXIS_DEADLINE": str(time.time() + processes.START_MARGIN - 1)}):
            with self.assertRaises(Refused) as caught:
                processes.start(self.db, row, config, "start-a", {"command": "nap", "arguments": "{}"})
        self.assertIn("not enough time", str(caught.exception))
        self.assertEqual(processes.running(self.db, row), 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM background_processes WHERE task=?", (row["id"],)).fetchone()[0], 0)
        with mock.patch.dict(os.environ, {"PRAXIS_DEADLINE": str(time.time() + 300)}):
            self.assertEqual(processes.start(self.db, row, config, "start-b", {"command": "nap", "arguments": "{}"})[0]["state"],
                             "running")
        self.assertEqual(processes.stop(self.db, row, config, "stop-b", {"process": "p1"})[0]["state"], "stopped")

    @SANDBOXED
    def test_stop_wait_bounded_by_deadline(self):
        """I5: stop waits no longer than the time left before the deadline (minus a margin) and then reports running."""
        from framex_agents import processes
        self.register(NAP)
        row, config = self.direct("nap")
        processes.start(self.db, row, config, "start-a", {"command": "nap", "arguments": "{}"})
        entry = processes._REGISTRY[(row["id"], "p1")]
        entry.handle.stop = lambda: time.sleep(5)
        began = time.monotonic()
        with mock.patch.dict(os.environ, {"PRAXIS_DEADLINE": str(time.time() + processes.STOP_MARGIN + 1)}):
            output, evidence = processes.stop(self.db, row, config, "stop-a", {"process": "p1"})
        self.assertLess(time.monotonic() - began, 3, "the wait ends before the deadline, not after STOP_WAIT")
        self.assertEqual(output, {"process": "p1", "state": "running", "exit_code": 0})
        self.assertIn("deadline", evidence["note"])
        self.assertEqual(processes.running(self.db, row), 1)
        del entry.handle.stop
        entry.stop_requested = False
        self.assertEqual(processes.stop(self.db, row, config, "stop-b", {"process": "p1"})[0]["state"], "stopped")

    @SANDBOXED
    def test_process_output_never_satisfies_required_folder(self):
        """Ruling 8 holds for folders: files a background process put below a required folder do not count."""
        maker = descriptor("maker", ["-c", "mkdir -p vendor; echo x > vendor/x.py; exec /bin/sleep 30"], background=True)
        self.register(maker, PAUSE)
        task = create_assistant(self.db, "Make", BINARY, self.workspace,
                                fixture=[old.first(start_action("maker"), ["vendor"]), run_action("pause"), stop_action("p1"),
                                         old.finish(), {"kind": "blocked", "text": "Not mine."}],
                                allow_commands=["maker", "pause"])
        self.assertNotEqual(self.run_task(task)["status"], "completed")
        self.assertTrue((self.workspace / "vendor" / "x.py").exists())
        checks = [check for reply in self.replies(task, "_praxis_audit") for check in reply["evidence"]["checks"]]
        [folder] = [check for check in checks if check.get("path") == "vendor"]
        self.assertFalse(folder["verified"])




class DownloadGateTests(unittest.TestCase):
    """Ruling 11: while a background process with allowed_hosts runs, a code run or start in an untrusted
    workspace needs trust, as if model-authored files existed."""
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    register = ProcessTests.register
    replies = BackgroundTests.replies
    feedback = BackgroundTests.feedback

    NET_BG = descriptor("netbg", ["-c", "exec /bin/sleep 30"], background=True, allowed_hosts=["example.org"])
    CODE = {"version": commands.VERSION, "name": "code", "description": "Run a workspace shell script.",
            "program": "/bin/sh", "argv": ["{script}"],
            "arguments": {"script": {"kind": "path", "suffix": [".sh"], "exists": True}},
            "runs_workspace_code": True, "timeout_seconds": 10, "output_bytes": 4096}

    def task(self, action):
        # w.sh is the operator's: without the running network process the code run would need no trust.
        (self.workspace / "w.sh").write_text("echo ran\n")
        self.register(self.NET_BG, self.CODE, CODE_BG)
        return create_assistant(self.db, "Download and run", BINARY, self.workspace,
                                fixture=[old.first(start_action("netbg")), action, stop_action("p1"), old.finish()],
                                allow_commands=["netbg", "code", "codebg"])

    @MACOS
    def test_code_run_needs_trust_while_network_process_runs(self):
        task = self.task(run_action("code", script="w.sh"))
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertIn("framex-agents trust", result["answer"])
        self.assertIn("p1", result["answer"])
        self.assertEqual(self.calls(task, "_praxis_run"), [])
        self.assertIn("uses the network is running (p1)", result["answer"])
        self.assertEqual(self.db.execute("SELECT state FROM background_processes WHERE task=?", (task,)).fetchone()[0],
                         "stopped", "the task end stops the network process")

    @MACOS
    def test_code_start_needs_trust_while_network_process_runs(self):
        task = self.task(start_action("codebg", script="w.sh"))
        result = self.run_task(task)
        self.assertEqual(result["status"], "awaiting_user", result)
        self.assertEqual(len(self.calls(task, "_praxis_start")), 1, "only the network process started")

    @MACOS
    def test_code_run_allowed_when_trusted(self):
        commands.trust(self.db, self.workspace)
        task = self.task(run_action("code", script="w.sh"))
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(self.feedback(task), [])
        [run] = self.replies(task, "_praxis_run")
        self.assertEqual(run["output"]["stdout"], "ran\n")
        self.assertTrue(run["evidence"]["trustId"], "the run used the trust record")
        self.assertIs(run["evidence"]["tainted"], True, "a run beside a network process is tainted")

    @MACOS
    def test_effect_time_recheck(self):
        """The host rechecks at execution: a code run while a network process runs needs trust there too."""
        from framex_agents import processes
        from framex_agents.runtime import Refused
        (self.workspace / "w.sh").write_text("echo ran\n")
        self.register(self.NET_BG, self.CODE)
        row, config = ReviewFixTests.direct(self, "netbg", "code")
        processes.start(self.db, row, config, "start-a", {"command": "netbg", "arguments": "{}"})
        with self.assertRaises(Refused):
            commands.perform(self.db, row, config, "run-a", {"command": "code", "arguments": json.dumps({"script": "w.sh"})})
        processes.stop(self.db, row, config, "stop-a", {"process": "p1"})


if __name__ == "__main__":
    unittest.main()
