"""Sandboxed command runner: refusals before start, sandbox negatives, limits, snapshots, canary."""
import http.server
import json
import os
import re
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import command_runner, commands
from framex_agents.runtime import Refused

KIND = command_runner.sandbox_kind()
SANDBOXED = unittest.skipIf(KIND is None, f"no sandbox tool on {sys.platform} (needs sandbox-exec or bwrap)")
CANARY = "sk-FRAMEX-CANARY-0000"


def spec(program, argv=(), timeout=10, output=65536, **extra):
    descriptor = commands.validate({
        "version": commands.VERSION, "name": "probe", "description": "Test probe.", "program": program,
        "argv": list(argv), "arguments": {}, "runs_workspace_code": False,
        "timeout_seconds": timeout, "output_bytes": output, **extra})
    return {"descriptor": descriptor, "sha256": commands.fingerprint(descriptor),
            "program_sha256": commands.program_hash(program)}


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "files"
        self.workspace.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()

    def run_command(self, program, *argv, **options):
        command = spec(program, argv, **options)
        return command_runner.execute_run(command, [program, *argv], self.workspace)

    def home_file(self, name, content):
        path = Path.home() / name
        self.assertFalse(path.exists(), f"refusing to overwrite {path}")
        path.write_text(content)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        return path

    def test_no_sandbox_is_refusal(self):
        marker = self.workspace / "marker"
        with mock.patch.object(command_runner, "sandbox_kind", return_value=None):
            with self.assertRaises(Refused):
                self.run_command("/usr/bin/touch", str(marker))
        self.assertFalse(marker.exists())

    @SANDBOXED
    def test_changed_program_refuses(self):
        program = self.root / "echo"
        shutil.copy("/bin/echo", program)
        command = spec(str(program), ["hi"])
        with program.open("ab") as handle:
            handle.write(b"\0changed")
        with self.assertRaisesRegex(Refused, "re-register"):
            command_runner.execute_run(command, [str(program), "hi"], self.workspace)

    @SANDBOXED
    def test_snapshot_limit_refuses_before_start(self):
        many = self.workspace / "many"
        many.mkdir()
        for index in range(10001):
            (many / f"{index}.txt").touch()
        marker = self.workspace / "marker"
        with self.assertRaisesRegex(Refused, "10000"):
            self.run_command("/usr/bin/touch", str(marker))
        self.assertFalse(marker.exists())

    @SANDBOXED
    def test_network_denied(self):
        output, _ = self.run_command("/usr/bin/curl", "-sS", "-m", "3", "http://1.1.1.1")
        self.assertNotEqual(output["exit_code"], 0)

    @SANDBOXED
    def test_write_outside_denied(self):
        output, _ = self.run_command("/usr/bin/touch", str(self.outside / "x"))
        self.assertNotEqual(output["exit_code"], 0)
        self.assertFalse((self.outside / "x").exists())

    @SANDBOXED
    def test_home_read_denied(self):
        secret = self.home_file(".framex-runner-test-secret", "secret-in-home")
        output, _ = self.run_command("/bin/cat", str(secret))
        self.assertNotEqual(output["exit_code"], 0)
        self.assertNotIn("secret-in-home", output["stdout"])

    @SANDBOXED
    def test_writes_inside_reported(self):
        output, evidence = self.run_command("/usr/bin/touch", str(self.workspace / "out.txt"))
        self.assertEqual(output["exit_code"], 0)
        self.assertEqual([(c["path"], c["change"]) for c in output["changed"]], [("out.txt", "created")])
        self.assertEqual(output["changed"][0]["sha256"], commands.hashlib.sha256(b"").hexdigest())
        self.assertEqual(output["rows"], [{"changedPath": "out.txt"}])
        self.assertEqual(evidence["sandbox"], KIND)
        self.assertEqual(evidence["argv"], ["/usr/bin/touch", str(self.workspace / "out.txt")])

    @SANDBOXED
    def test_changed_and_deleted_reported(self):
        (self.workspace / "a.txt").write_text("a")
        (self.workspace / "b.txt").write_text("b")
        output, _ = self.run_command("/bin/sh", "-c", "echo x > a.txt; rm b.txt")
        self.assertEqual([(c["path"], c["change"]) for c in output["changed"]], [("a.txt", "changed"), ("b.txt", "deleted")])
        self.assertEqual(output["rows"], [{"changedPath": "a.txt"}])

    @SANDBOXED
    def test_timeout_kills_grandchildren(self):
        started, original = [], subprocess.Popen

        def popen(*args, **options):
            process = original(*args, **options)
            started.append(process.pid)
            return process
        start = time.monotonic()
        with mock.patch.object(command_runner.subprocess, "Popen", popen):
            output, _ = self.run_command("/bin/sh", "-c", "sleep 30 & sleep 30", timeout=1)
        self.assertLess(time.monotonic() - start, 5)
        self.assertIsNotNone(output["signal"])
        self.assertIsNone(output["exit_code"])
        left = subprocess.run(["/usr/bin/pgrep", "-g", str(started[-1])], capture_output=True, text=True)
        self.assertEqual(left.stdout.split(), [])

    @SANDBOXED
    def test_output_flood_is_truncated(self):
        output, _ = self.run_command("/usr/bin/yes", timeout=1)
        self.assertLessEqual(len(output["stdout"].encode()), 65536)
        self.assertGreater(output["stdout_bytes"], 65536)

    @SANDBOXED
    def test_fork_bomb_bounded(self):
        start = time.monotonic()
        self.run_command("/bin/sh", "-c", ":(){ :|:& };:", timeout=2)
        self.assertLess(time.monotonic() - start, 10)
        output, _ = self.run_command("/bin/echo", "alive")
        self.assertEqual((output["exit_code"], output["stdout"]), (0, "alive\n"))

    @SANDBOXED
    def test_process_count_bounded(self):
        output, evidence = self.run_command("/bin/sh", "-c", "for i in $(seq 300); do sleep 5 & done; wait", timeout=2)
        self.assertEqual(evidence["limits"]["new_processes"], 256)
        self.assertIn("fork", output["stderr"])

    @SANDBOXED
    def test_environment_has_no_keys(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": CANARY}):
            output, _ = self.run_command("/usr/bin/env")
        self.assertNotIn("OPENAI_API_KEY", output["stdout"])
        names = {line.split("=", 1)[0] for line in output["stdout"].splitlines()}
        self.assertLessEqual(names, {"PATH", "LANG", "HOME", "TMPDIR", "PWD", "SHLVL", "_"})

    @SANDBOXED
    def test_canary_key_never_appears(self):
        env_file = self.home_file(".framex-canary.env", f"OPENAI_API_KEY={CANARY}\n")
        receipts = []
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": CANARY}):
            receipts.append(self.run_command("/usr/bin/env"))
            receipts.append(self.run_command("/bin/cat", str(env_file)))
            receipts.append(self.run_command("/bin/sh", "-c", "env > out.txt"))
        for output, evidence in receipts:
            self.assertNotIn(CANARY, json.dumps([output, evidence]))
        self.assertIn("out.txt", [c["path"] for c in receipts[2][0]["changed"]])
        for path in self.workspace.rglob("*"):
            if path.is_file():
                self.assertNotIn(CANARY, path.read_text(errors="replace"))

    @SANDBOXED
    def test_extra_read_allows_toolchain(self):
        toolchain = self.outside / "toolchain"
        toolchain.mkdir()
        (toolchain / "data.txt").write_text("toolchain data")
        denied, _ = self.run_command("/bin/cat", str(toolchain / "data.txt"))
        self.assertNotEqual(denied["exit_code"], 0)
        allowed, _ = self.run_command("/bin/cat", str(toolchain / "data.txt"), extra_read=[str(toolchain)])
        self.assertEqual((allowed["exit_code"], allowed["stdout"]), (0, "toolchain data"))

    @SANDBOXED
    def test_precomputed_snapshot_is_used(self):
        before = command_runner.snapshot(self.workspace)
        (self.workspace / "late.txt").write_text("late")
        output, _ = command_runner.execute_run(spec("/bin/echo", ["hi"]), ["/bin/echo", "hi"], self.workspace, before=before)
        self.assertEqual([(c["path"], c["change"]) for c in output["changed"]], [("late.txt", "created")])

    @SANDBOXED
    def test_signal_outside_sandbox_denied(self):
        outside = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(outside.wait)
        self.addCleanup(outside.kill)
        output, _ = self.run_command("/bin/kill", "-9", str(outside.pid))
        self.assertNotEqual(output["exit_code"], 0)
        time.sleep(0.2)
        self.assertIsNone(outside.poll())

    def run_detached(self, script, write_after):
        """Run a perl script whose detached child writes pid.txt, then late.txt after write_after seconds."""
        start = time.monotonic()
        output, evidence = self.run_command("/usr/bin/perl", "-e", script, timeout=2)
        self.assertLess(time.monotonic() - start, 2 + 2 + 5)
        pid = int((self.workspace / "pid.txt").read_text())
        gone = False
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                gone = True
                break
            time.sleep(0.02)
        if not gone:
            os.kill(pid, 9)
        time.sleep(max(0.0, write_after + 1 - (time.monotonic() - start)))
        return output, evidence, gone

    @SANDBOXED
    def test_detached_child_is_killed(self):
        output, evidence, gone = self.run_detached(
            "use POSIX; if (fork() == 0) { POSIX::setsid(); open(F, '>pid.txt'); print F $$; close F; "
            "sleep 5; open(G, '>late.txt'); exit 0 } sleep 30", write_after=5)
        self.assertTrue(gone)
        self.assertIs(output["escaped_processes"], True)
        self.assertFalse((self.workspace / "late.txt").exists())
        self.assertNotIn("late.txt", [c["path"] for c in output["changed"]])

    @SANDBOXED
    def test_detached_child_without_descriptors_is_killed(self):
        output, _, gone = self.run_detached(
            "use POSIX; if (fork() == 0) { POSIX::setsid(); open(F, '>pid.txt'); print F $$; close F; "
            "POSIX::close($_) for 0..255; sleep 4; open(G, '>late.txt'); exit 0 } sleep 1", write_after=4)
        self.assertTrue(gone, "a detached child with its cwd in the workspace must be found and killed")
        self.assertIs(output["escaped_processes"], True)
        self.assertFalse((self.workspace / "late.txt").exists())

    @SANDBOXED
    def test_workspace_search_timeout_is_stated(self):
        original = command_runner.run_quietly

        def slow(command):
            if "cwd" in command:
                raise subprocess.TimeoutExpired(command, command_runner.LSOF_SECONDS)
            return original(command)
        with mock.patch.object(command_runner, "run_quietly", slow):
            output, evidence, gone = self.run_detached(
                "use POSIX; if (fork() == 0) { POSIX::setsid(); open(F, '>pid.txt'); print F $$; close F; "
                "sleep 5; exit 0 } sleep 30", write_after=0)
        self.assertTrue(gone, "the marker search alone must still find a child that kept its descriptors")
        self.assertIn("the workspace search timed out", evidence["containment"])

    @unittest.skipUnless(KIND == "sandbox-exec", "macOS sandbox-exec only; this machine has " + str(KIND))
    def test_unrelated_process_in_workspace_survives(self):
        holder = []

        def start_holder():
            time.sleep(0.3)
            holder.append(subprocess.Popen(["/bin/sh", "-c", "exec 3>>held.txt; exec /bin/sleep 20"], cwd=self.workspace))
        thread = threading.Thread(target=start_holder)
        thread.start()
        output, _ = self.run_command("/bin/sleep", "1")
        thread.join()
        self.addCleanup(holder[0].wait)
        self.addCleanup(holder[0].kill)
        self.assertIsNone(holder[0].poll(), "a process of the host started during the run was killed")
        self.assertIsNot(output["escaped_processes"], True)

    @unittest.skipUnless(KIND == "sandbox-exec", "macOS sandbox-exec only; this machine has " + str(KIND))
    def test_clean_run_containment_is_unknown_on_macos(self):
        output, evidence = self.run_command("/bin/sh", "-c", "echo indexed > a.txt")
        self.assertIsNone(output["escaped_processes"])
        self.assertIn("cannot be found", evidence["containment"])

    @SANDBOXED
    def test_post_run_hashing_has_a_byte_ceiling(self):
        with mock.patch.object(command_runner, "HASH_BYTES", 10):
            output, _ = self.run_command("/bin/sh", "-c", "printf 1234567 > a.txt; printf 7654321 > b.txt")
        hashed = {c["path"]: c for c in output["changed"]}
        self.assertEqual(set(hashed), {"a.txt", "b.txt"})
        unhashed = [c for c in hashed.values() if c["sha256"] is None]
        self.assertEqual(len(unhashed), 1)
        self.assertEqual((unhashed[0]["size"], unhashed[0]["error"]), (7, "not hashed (byte ceiling)"))
        self.assertIn("hashing continued with later files that fit", output["snapshot_note"])

    @SANDBOXED
    def test_unhashed_files_are_changed_or_unverified(self):
        (self.workspace / "big1.txt").write_text("a" * 20)
        (self.workspace / "big2.txt").write_text("b" * 20)
        (self.workspace / "small.txt").write_text("s")
        command = ["/bin/sh", "-c", "printf %020d 0 > big2.txt"]
        with mock.patch.object(command_runner, "HASH_BYTES", 10):
            before = command_runner.snapshot(self.workspace)
            self.assertEqual(before["big1.txt"]["error"], "not hashed (byte ceiling)")
            self.assertIsNotNone(before["small.txt"]["sha256"])
            time.sleep(0.01)
            output, _ = command_runner.execute_run(spec(command[0], command[1:]), command, self.workspace, before=before)
        changes = {c["path"]: c["change"] for c in output["changed"]}
        self.assertEqual(changes, {"big1.txt": "unverified", "big2.txt": "changed"})
        # rows hold only hashed (recorded) effects; the unhashed file stays in changed with its reason.
        self.assertEqual(output["rows"], [])
        big2 = next(c for c in output["changed"] if c["path"] == "big2.txt")
        self.assertIsNone(big2["sha256"])
        self.assertIn("not hashed", big2["error"])
        self.assertIn("not hashed", output["snapshot_note"])

    @SANDBOXED
    def test_unreadable_file_after_run_is_reported(self):
        output, _ = self.run_command("/bin/sh", "-c", "echo x > locked; chmod 000 locked")
        self.addCleanup(lambda: (self.workspace / "locked").chmod(0o600))
        self.assertEqual([(c["path"], c["change"], c["sha256"]) for c in output["changed"]], [("locked", "created", None)])
        self.assertEqual(output["rows"], [])
        self.assertTrue(output["changed"][0]["error"])

    def test_unreadable_workspace_is_refusal(self):
        with self.assertRaises(Refused):
            command_runner.snapshot(self.root / "missing")

    @SANDBOXED
    def test_post_run_snapshot_has_a_ceiling(self):
        with mock.patch.object(command_runner, "SNAPSHOT_LIMIT", 5):
            output, _ = self.run_command("/bin/sh", "-c", "for i in $(seq 80); do : > f$i; done")
        self.assertEqual(len(output["changed"]), 50)
        self.assertIn("more than 50 files", output["snapshot_note"])
        self.assertNotIn("deleted", [c["change"] for c in output["changed"]])

    @SANDBOXED
    def test_limits_applied_without_preexec_fn(self):
        calls, original = [], subprocess.Popen

        def popen(*args, **options):
            calls.append(dict(options, watchdog=command_runner.WATCHDOG in args[0]))
            return original(*args, **options)
        with mock.patch.object(command_runner.subprocess, "Popen", popen):
            output, _ = self.run_command("/bin/sh", "-c", "ulimit -t; ulimit -c; ulimit -u", timeout=7)
        self.assertTrue(all(o.get("preexec_fn") is None for o in calls))
        runs = [o for o in calls if o.get("pass_fds") and not o["watchdog"]]
        self.assertEqual(len(runs), 1)
        self.assertEqual(len([o for o in calls if o["watchdog"]]), 1)
        self.assertTrue(runs[0]["start_new_session"])
        cpu, core, nproc = output["stdout"].split()
        self.assertEqual((cpu, core), ("7", "0"))
        self.assertLess(int(nproc), command_runner.resource.getrlimit(command_runner.resource.RLIMIT_NPROC)[1] + 1)

    def test_process_count_failure_is_refusal(self):
        marker = self.workspace / "marker"
        with mock.patch.object(command_runner, "sandbox_kind", return_value="sandbox-exec"), \
                mock.patch.object(command_runner.subprocess, "run", side_effect=subprocess.TimeoutExpired("ps", 10)):
            with self.assertRaises(Refused):
                self.run_command("/usr/bin/touch", str(marker))
        self.assertFalse(marker.exists())

    def test_before_is_keyword_only(self):
        with self.assertRaises(TypeError):
            command_runner.execute_run(spec("/bin/echo"), ["/bin/echo"], self.workspace, {})

    @SANDBOXED
    def test_unhashed_before_hashed_after_is_unverified(self):
        (self.workspace / "big.txt").write_text("a" * 20)
        (self.workspace / "locked.txt").write_text("l")
        (self.workspace / "locked.txt").chmod(0)
        self.addCleanup(lambda: (self.workspace / "locked.txt").chmod(0o600))
        with mock.patch.object(command_runner, "HASH_BYTES", 10):
            before = command_runner.snapshot(self.workspace)
        self.assertEqual(before["big.txt"]["error"], "not hashed (byte ceiling)")
        self.assertEqual(before["locked.txt"]["error"], "unreadable")
        (self.workspace / "locked.txt").chmod(0o600)
        output, _ = command_runner.execute_run(spec("/bin/echo", ["hi"]), ["/bin/echo", "hi"], self.workspace, before=before)
        changes = {c["path"]: (c["change"], c["error"]) for c in output["changed"]}
        self.assertEqual(changes, {"big.txt": ("unverified", "content not compared (not hashed (byte ceiling))"),
                                   "locked.txt": ("unverified", "content not compared (unreadable)")})
        self.assertEqual(output["rows"], [])

    @SANDBOXED
    def test_recheck_timeout_is_stated(self):
        original, calls = command_runner.run_quietly, []

        def flaky(command):
            calls.append(command)
            if "+D" in command and len([c for c in calls if "+D" in c]) > 2:
                raise subprocess.TimeoutExpired(command, command_runner.LSOF_SECONDS)
            return original(command)
        with mock.patch.object(command_runner, "run_quietly", flaky):
            output, evidence, gone = self.run_detached(
                "use POSIX; if (fork() == 0) { POSIX::setsid(); open(F, '>pid.txt'); print F $$; close F; "
                "sleep 5; exit 0 } sleep 30", write_after=0)
        self.assertTrue(gone)
        self.assertIn("re-check: the run temp dir search timed out", evidence["containment"])

    @unittest.skipUnless(KIND == "bwrap", "Linux bwrap only; this machine has " + str(KIND))
    def test_bwrap_hides_other_tmp(self):
        marker = tempfile.NamedTemporaryFile(dir="/tmp", prefix="framex-host-marker-")
        self.addCleanup(marker.close)
        output, evidence = self.run_command("/bin/ls", "/tmp")
        self.assertEqual(output["exit_code"], 0)
        self.assertNotIn(Path(marker.name).name, output["stdout"])
        self.assertTrue(evidence["memory_bounded"])


MACOS = unittest.skipUnless(KIND == "sandbox-exec", "macOS sandbox-exec only; this machine has " + str(KIND))
PROXY_NAMES = {"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy"}


def net(proxy, listen, connect, exposed=(), reason=None):
    return {"proxy": proxy, "listen": listen, "connect": connect, "exposed": list(exposed), "reason": reason}


def free_port():
    """A TCP port that is free on 127.0.0.1 right now (the kernel picks it)."""
    probe = socket.socket()
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


class HostServer:
    """An HTTP server of the host (outside every sandbox) on 127.0.0.1; it answers every GET with a body."""

    def __init__(self, body=b"hello-from-host"):
        class Answer(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class LaunchTests(unittest.TestCase):
    """Handles: cancellation, live output into a spool, declared network in the sandbox."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "files"
        self.workspace.mkdir()

    def launch(self, program, *argv, timeout=10, output=65536, **options):
        handle = command_runner.launch(spec(program, argv, timeout=timeout, output=output), [program, *argv], self.workspace,
                                       **options)
        self.addCleanup(handle.stop)
        return handle

    def run_net(self, program, *argv, **options):
        return self.launch(program, *argv, **options).wait()

    def host_server(self):
        server = HostServer()
        self.addCleanup(server.close)
        return server

    @SANDBOXED
    def test_should_stop_cancels_within_a_second(self):
        handle = self.launch("/bin/sleep", "30", timeout=60)
        self.assertTrue(handle.alive())
        start, calls = time.monotonic(), []

        def should_stop():
            calls.append(time.monotonic())
            return time.monotonic() - start > 1
        output, evidence = handle.wait(should_stop)
        self.assertLessEqual(time.monotonic() - start, 4)
        self.assertIs(output["cancelled"], True)
        self.assertIs(output["timed_out"], False)
        self.assertIsNone(output["exit_code"])
        self.assertEqual(output["signal"], "SIGTERM")
        self.assertFalse(handle.alive())
        self.assertTrue(all(b - a >= 0.45 for a, b in zip(calls, calls[1:])), "should_stop polled more often than every 0.5 s")
        left = subprocess.run(["/usr/bin/pgrep", "-g", str(handle.pid)], capture_output=True, text=True)
        self.assertEqual(left.stdout.split(), [])
        self.assertEqual(evidence["network"], net(False, [], []))

    @SANDBOXED
    def test_normal_run_is_not_cancelled(self):
        output, _ = command_runner.execute_run(spec("/bin/echo", ["hi"]), ["/bin/echo", "hi"], self.workspace)
        self.assertIs(output["cancelled"], False)
        self.assertEqual((output["exit_code"], output["stdout"]), (0, "hi\n"))

    @SANDBOXED
    def test_stop_from_another_thread_returns_one_receipt(self):
        handle = self.launch("/bin/sleep", "30", timeout=60)
        receipts = []
        waiter = threading.Thread(target=lambda: receipts.append(handle.wait()))
        waiter.start()
        time.sleep(0.5)
        start = time.monotonic()
        stopped = handle.stop()
        waiter.join(10)
        self.assertFalse(waiter.is_alive())
        self.assertLessEqual(time.monotonic() - start, 4)
        self.assertIs(stopped[0]["cancelled"], True)
        self.assertEqual(receipts, [stopped])
        self.assertEqual(handle.stop(), stopped, "a second stop returns the same receipt")
        self.assertFalse(handle.alive())

    @SANDBOXED
    def test_concurrent_stops_return_one_receipt(self):
        handle = self.launch("/bin/sleep", "30", timeout=60)
        collected = []
        collector = threading.Thread(target=lambda: collected.append(handle.wait()))
        collector.start()
        time.sleep(0.5)
        stops = []
        threads = [threading.Thread(target=lambda: stops.append(handle.stop())) for _ in range(2)]
        start = time.monotonic()
        for thread in threads:
            thread.start()
        for thread in threads + [collector]:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.assertLessEqual(time.monotonic() - start, 4)
        self.assertEqual(len(stops), 2)
        self.assertIs(stops[0][0]["cancelled"], True)
        self.assertEqual(stops, [collected[0]] * 2, "concurrent stops share the collector's receipt")
        self.assertFalse(handle.alive())

    @SANDBOXED
    def test_output_reaches_spool_while_running(self):
        from framex_agents.spool import Spool
        spool = Spool(self.root / "run.spool")
        self.addCleanup(spool.remove)
        handle = self.launch("/bin/sh", "-c", "echo early; echo warn >&2; sleep 3; echo late", spool=spool)
        receipts = []
        waiter = threading.Thread(target=lambda: receipts.append(handle.wait()))
        waiter.start()
        deadline, seen = time.monotonic() + 2.5, b""
        while b"early" not in seen and time.monotonic() < deadline:
            seen = spool.read(0)["data"]
            time.sleep(0.05)
        self.assertIn(b"early", seen)
        self.assertTrue(waiter.is_alive(), "the line must be visible before wait returns")
        waiter.join(15)
        output = receipts[0][0]
        self.assertEqual(output["stdout"], "early\nlate\n")
        data = spool.read(0)["data"]
        self.assertIn(b"[out] early\n", data)
        self.assertIn(b"[err] warn\n", data)
        self.assertIn(b"late", data)

    @MACOS
    def test_proxy_port_only(self):
        from framex_agents import egress
        target = self.host_server()
        proxy = egress.Proxy(resolver=lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))],
                             blocked=lambda address: False)
        proxy.start()
        self.addCleanup(proxy.stop)
        token = proxy.register([f"allowed.test:{target.port}"])
        network = {"proxy_url": proxy.url(token), "listen": [], "connect": []}
        output, evidence = self.run_net("/usr/bin/curl", "-sS", "-m", "5", f"http://allowed.test:{target.port}/", network=network)
        self.assertEqual((output["exit_code"], output["stdout"]), (0, "hello-from-host"), output["stderr"])
        self.assertEqual(evidence["network"], net(True, [], []))
        self.assertEqual([e["host"] for e in proxy.log(token)], ["allowed.test"])
        direct, _ = self.run_net("/usr/bin/curl", "-sS", "-m", "3", "--noproxy", "*", "http://1.1.1.1", network=network)
        self.assertNotEqual(direct["exit_code"], 0)
        local, _ = self.run_net("/usr/bin/curl", "-sS", "-m", "3", "--noproxy", "*", f"http://127.0.0.1:{target.port}/",
                                network=network)
        self.assertNotEqual(local["exit_code"], 0, "only the proxy port is reachable, not the host's other services")
        resolved, _ = self.run_net("/usr/bin/python3", "-c", "import socket; socket.getaddrinfo('example.com', 80)",
                                   network=network)
        self.assertNotEqual(resolved["exit_code"], 0, "name resolution inside the sandbox must stay impossible")
        for out, ev in [(output, evidence)]:
            self.assertNotIn(token, json.dumps([out, ev]))

    @MACOS
    def test_listen_and_connect_declared_port(self):
        LISTEN_PORT = free_port()
        (self.workspace / "index.html").write_text("served-from-sandbox")
        server = self.launch("/usr/bin/python3", "-m", "http.server", "--bind", "127.0.0.1", str(LISTEN_PORT), timeout=30,
                             network={"proxy_url": None, "listen": [LISTEN_PORT], "connect": []})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", LISTEN_PORT), 0.2).close()
                break
            except OSError:
                self.assertTrue(server.alive(), "the sandboxed server ended before it listened")
                time.sleep(0.05)
        else:
            self.fail("the sandboxed server never listened")
        allowed, evidence = self.run_net("/usr/bin/curl", "-sS", "-m", "3", f"http://127.0.0.1:{LISTEN_PORT}/index.html",
                                         network={"proxy_url": None, "listen": [], "connect": [LISTEN_PORT]})
        self.assertEqual((allowed["exit_code"], allowed["stdout"]), (0, "served-from-sandbox"), allowed["stderr"])
        self.assertEqual(evidence["network"], net(False, [], [LISTEN_PORT]))
        denied, _ = self.run_net("/usr/bin/curl", "-sS", "-m", "3", f"http://127.0.0.1:{LISTEN_PORT}/index.html")
        self.assertNotEqual(denied["exit_code"], 0)
        output, evidence = server.stop()
        self.assertIs(output["cancelled"], True)
        self.assertEqual(evidence["network"], net(False, [LISTEN_PORT], []))
        with self.assertRaises(ConnectionRefusedError, msg="the stopped server still listens"):
            socket.create_connection(("127.0.0.1", LISTEN_PORT), 1).close()

    @MACOS
    def test_undeclared_local_service_unreachable(self):
        service = self.host_server()
        other = self.host_server()
        output, _ = self.run_net("/usr/bin/curl", "-sS", "-m", "3", f"http://127.0.0.1:{service.port}/",
                                 network={"proxy_url": None, "listen": [], "connect": [other.port]})
        self.assertNotEqual(output["exit_code"], 0)
        reached, _ = self.run_net("/usr/bin/curl", "-sS", "-m", "3", f"http://127.0.0.1:{other.port}/",
                                  network={"proxy_url": None, "listen": [], "connect": [other.port]})
        self.assertEqual(reached["exit_code"], 0, "the declared port is the control: it must be reachable")
        bound, _ = self.run_net("/usr/bin/python3", "-c", f"import socket; socket.socket().bind(('127.0.0.1', {other.port + 1}))",
                                network={"proxy_url": None, "listen": [], "connect": [other.port]})
        self.assertNotEqual(bound["exit_code"], 0, "an undeclared port cannot be bound")

    @SANDBOXED
    def test_token_fragment_never_reaches_a_short_tail(self):
        # Review regression: bound 40, a 32-character token, stream Z*20 + token + Y*10 + token.
        token = "0123456789abcdef0123456789abcdef"
        network = {"proxy_url": f"http://{token}:x@127.0.0.1:9", "listen": [], "connect": []}
        if KIND == "bwrap":
            self.skipTest("network fields are refused with bwrap")
        stream = "Z" * 20 + token + "Y" * 10 + token
        output, _ = self.run_net("/usr/bin/printf", stream, output=40, network=network)
        self.assertEqual(output["stdout_bytes"], len(stream))
        self.assertLessEqual(len(output["stdout"].encode()), 40)
        for size in range(6, len(token) + 1):
            for at in range(len(token) - size + 1):
                self.assertNotIn(token[at:at + size], output["stdout"], f"token fragment of {size} characters leaked")

    @SANDBOXED
    def test_encoded_token_forms_are_redacted_in_tail_and_spool(self):
        import base64
        from framex_agents.spool import Spool
        token = "0123456789abcdef0123456789abcdef"
        basic = base64.b64encode(f"{token}:x".encode()).decode()
        percent = "%30%31%32%33%34%35%36%37%38%39%61%62%63%64%65%66" * 2
        if KIND == "bwrap":
            self.skipTest("network fields are refused with bwrap")
        spool = Spool(self.root / "run.spool")
        self.addCleanup(spool.remove)
        script = (f"printf 'raw {token[:16]}'; sleep 0.3; printf '{token[16:]} end\\n'; "
                  f"printf 'auth Basic {basic[:10]}'; sleep 0.3; printf '{basic[10:]}\\n'; "
                  f"printf 'pct %s\\n' '{percent}'; printf 'Proxy %s\\n' '{token}' >&2; printf 'cut {token[:12]}'")
        output, evidence = self.run_net("/bin/sh", "-c", script, spool=spool,
                                        network={"proxy_url": f"http://{token}:x@127.0.0.1:9", "listen": [], "connect": []})
        data = spool.read(0)["data"].decode()
        recorded = json.dumps([output, {k: v for k, v in evidence.items() if k != "argv"}])  # this argv holds them
        for where in (output["stdout"], output["stderr"], data, recorded):
            self.assertNotIn(token, where)
            self.assertNotIn(basic, where)
            self.assertNotIn(basic[:12], where)
            self.assertNotIn(percent, where)
            self.assertNotIn(token[:12], where, "a held partial token is masked when the stream ends")
        self.assertIn("raw [proxy token] end", output["stdout"])
        self.assertIn("auth Basic [proxy token]", output["stdout"])
        self.assertIn("pct [proxy token]", output["stdout"])
        self.assertIn("Proxy [proxy token]", output["stderr"])
        self.assertIn("[proxy token] end", data)  # the spool marks each record with its stream tag
        self.assertEqual(data.count("[proxy token]"), 5)

    @SANDBOXED
    def test_stop_inside_should_stop_does_not_deadlock(self):
        handle = self.launch("/bin/sleep", "30", timeout=60)
        returned = []

        def should_stop():
            returned.append(handle.stop())
            return False
        start = time.monotonic()
        output, _ = handle.wait(should_stop)
        self.assertLessEqual(time.monotonic() - start, 4)
        self.assertIs(output["cancelled"], True)
        self.assertEqual(returned[:1], [None])

    @SANDBOXED
    def test_context_manager_stops_a_running_handle(self):
        with command_runner.launch(spec("/bin/sleep", ["30"], timeout=60), ["/bin/sleep", "30"], self.workspace) as handle:
            self.assertTrue(handle.alive())
        self.assertFalse(handle.alive())
        self.assertIs(handle.stop()[0]["cancelled"], True)
        with command_runner.launch(spec("/bin/echo", ["hi"]), ["/bin/echo", "hi"], self.workspace) as done:
            receipt = done.wait()
        self.assertEqual(done.stop(), receipt)
        self.assertIs(receipt[0]["cancelled"], False)

    @MACOS
    def test_listener_on_every_interface_is_stopped(self):
        port = free_port()
        start = time.monotonic()
        handle = self.launch("/usr/bin/python3", "-m", "http.server", "--bind", "0.0.0.0", str(port), timeout=30,
                             network={"proxy_url": None, "listen": [port], "connect": []})
        output, evidence = handle.wait()
        self.assertLessEqual(time.monotonic() - start, 6)
        self.assertIs(output["cancelled"], True)
        self.assertIn(f"listener bound to *:{port}, not loopback; run stopped", evidence["containment"])
        self.assertIn("every 0.5 s", evidence["containment"])

    @MACOS
    def test_loopback_listener_keeps_running(self):
        port = free_port()
        handle = self.launch("/bin/sh", "-c", 'exec /usr/bin/python3 -m http.server --bind "$HOST" ' + str(port), timeout=30,
                             network={"proxy_url": None, "listen": [port], "connect": []})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.05)
        else:
            self.fail("the loopback server (bound to $HOST) never listened")
        time.sleep(1.5)
        self.assertTrue(handle.alive(), "a loopback listener must keep running")
        output, evidence = handle.stop()
        self.assertNotIn("not loopback", evidence["containment"])

    def assert_port_closed(self, port):
        with self.assertRaises(ConnectionRefusedError, msg=f"something still listens on {port}"):
            socket.create_connection(("127.0.0.1", port), 1).close()

    @MACOS
    def test_setsid_child_listener_is_stopped(self):
        # Review probe (a): a child leaves the process group, then binds 0.0.0.0 on the declared port.
        port = free_port()
        script = ('use POSIX; if (fork() == 0) { POSIX::setsid(); '
                  f'exec "/usr/bin/python3", "-m", "http.server", "--bind", "0.0.0.0", "{port}" }} sleep 30')
        start = time.monotonic()
        output, evidence = self.run_net("/usr/bin/perl", "-e", script, timeout=30,
                                        network={"proxy_url": None, "listen": [port], "connect": []})
        self.assertLessEqual(time.monotonic() - start, 8)
        self.assertIs(output["cancelled"], True)
        self.assertEqual(evidence["network"]["reason"], "listener_not_loopback")
        exposed = evidence["network"]["exposed"]
        self.assertEqual([(e["address"], e["port"], e["attributed"]) for e in exposed], [("*", port, True)])
        self.assertIsInstance(exposed[0]["pid"], int)
        self.assertIn(f"listener bound to *:{port}, not loopback; run stopped", evidence["containment"])
        self.assert_port_closed(port)

    @MACOS
    def test_daemonized_listener_does_not_outlive_run(self):
        # Review probe (b): double fork, setsid, chdir /usr, all descriptors closed, bind 0.0.0.0.
        port = free_port()
        daemon = (f"import socket, time\ns = socket.socket()\ns.bind(('0.0.0.0', {port}))\ns.listen()\n"
                  "time.sleep(30)")
        script = ('use POSIX; if (fork() == 0) { POSIX::setsid(); if (fork() == 0) { chdir "/usr"; '
                  'POSIX::close($_) for 0..255; exec "/usr/bin/python3", "-c", $ARGV[0] } exit 0 } exit 0')
        output, evidence = self.run_net("/usr/bin/perl", "-e", script, daemon, timeout=10,
                                        network={"proxy_url": None, "listen": [port], "connect": []})
        self.assert_port_closed(port)
        self.assertEqual(evidence["network"]["reason"], "listener_not_loopback")
        self.assertEqual([(e["address"], e["port"], e["attributed"]) for e in evidence["network"]["exposed"]],
                         [("*", port, True)])
        self.assertIs(output["escaped_processes"], True)

    @MACOS
    def test_listen_port_already_taken_is_refused(self):
        taken = self.host_server()
        with self.assertRaisesRegex(Refused, f"listen port {taken.port} already has a listener"):
            command_runner.launch(spec("/bin/echo"), ["/bin/echo"], self.workspace,
                                  network={"proxy_url": None, "listen": [taken.port], "connect": []})

    @MACOS
    def test_listen_without_lsof_is_refused(self):
        with mock.patch.object(command_runner, "LSOF", str(self.root / "no-lsof")):
            with self.assertRaisesRegex(Refused, "lsof"):
                command_runner.launch(spec("/bin/echo"), ["/bin/echo"], self.workspace,
                                      network={"proxy_url": None, "listen": [free_port()], "connect": []})

    def check_sequence(self, statuses):
        """Patch the port check: the pre-flight sees a free port, later checks return the given statuses in turn."""
        calls, real = [], command_runner.listeners

        def fake(ports):
            calls.append(ports)
            if len(calls) == 1:
                return real(ports)
            return [], statuses[(len(calls) - 2) % len(statuses)]
        return mock.patch.object(command_runner, "listeners", fake), calls

    @MACOS
    def test_listener_check_failure_stops_the_run(self):
        for statuses in (["error"], ["timeout", "timeout"]):
            with self.subTest(statuses=statuses):
                patch, _ = self.check_sequence(statuses)
                start = time.monotonic()
                with patch:
                    output, evidence = self.run_net("/bin/sleep", "30", timeout=60,
                                                    network={"proxy_url": None, "listen": [free_port()], "connect": []})
                self.assertLessEqual(time.monotonic() - start, 6)
                self.assertIs(output["cancelled"], True)
                self.assertEqual(evidence["network"]["reason"], "listener_check_failed")
                self.assertIn("listener check could not run; run stopped", evidence["containment"])

    @MACOS
    def test_one_check_timeout_is_tolerated(self):
        patch, calls = self.check_sequence(["timeout", "ok"])
        with patch:
            handle = self.launch("/bin/sleep", "30", timeout=60,
                                 network={"proxy_url": None, "listen": [free_port()], "connect": []})
            time.sleep(1.5)
            self.assertTrue(handle.alive(), "a single lsof timeout must not stop the run")
            output, evidence = handle.stop()
        self.assertGreater(len(calls), 4)
        self.assertIsNone(evidence["network"]["reason"])

    def test_bwrap_refuses_network_fields(self):
        marker = self.workspace / "marker"
        for network in ({"proxy_url": "http://t:x@127.0.0.1:9", "listen": [], "connect": []},
                        {"proxy_url": None, "listen": [8765], "connect": []},
                        {"proxy_url": None, "listen": [], "connect": [8765]}):
            with self.subTest(network=network), mock.patch.object(command_runner, "sandbox_kind", return_value="bwrap"):
                with self.assertRaisesRegex(Refused, "^network fields are not supported with bwrap in this version$"):
                    command_runner.launch(spec("/usr/bin/touch", [str(marker)]), ["/usr/bin/touch", str(marker)],
                                          self.workspace, network=network)
        self.assertFalse(marker.exists())

    def test_malformed_network_is_refused(self):
        for network in ({"proxy_url": "http://t:x@example.com:9", "listen": [], "connect": []},
                        {"proxy_url": None, "listen": [0], "connect": []},
                        {"proxy_url": None, "listen": [], "connect": ["80"]},
                        {"proxy_url": None, "listen": [], "connect": [], "hosts": ["a"]}):
            with self.subTest(network=network), self.assertRaises(Refused):
                command_runner.launch(spec("/bin/echo"), ["/bin/echo"], self.workspace, network=network)

    @SANDBOXED
    def test_env_has_proxy_and_no_keys(self):
        url = "http://0123456789abcdef0123456789abcdef:x@127.0.0.1:9"
        network = {"proxy_url": url, "listen": [], "connect": []}
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": CANARY}):
            if KIND == "bwrap":
                with self.assertRaises(Refused):
                    self.run_net("/usr/bin/env", network=network)
                return
            self.run_net("/bin/sh", "-c", "env > env.txt", network=network)
            printed, evidence = self.run_net("/usr/bin/env", network=network)
        env = dict(line.split("=", 1) for line in (self.workspace / "env.txt").read_text().splitlines())
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertLessEqual(set(env), {"PATH", "LANG", "HOME", "TMPDIR", "PWD", "SHLVL", "_"} | PROXY_NAMES)
        self.assertEqual({name: env[name] for name in PROXY_NAMES},
                         {"HTTP_PROXY": url, "HTTPS_PROXY": url, "http_proxy": url, "https_proxy": url,
                          "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
        receipt = json.dumps([printed, evidence])
        self.assertNotIn(CANARY, receipt)
        self.assertNotIn("0123456789abcdef0123456789abcdef", receipt, "the proxy token must not reach the receipt")
        self.assertIn("HTTP_PROXY=", printed["stdout"])
        self.assertEqual(evidence["network"], net(True, [], []))


class ExampleTests(unittest.TestCase):
    EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "commands"
    NAMES = {"test-python", "test-framex", "pdf", "docx", "xlsx", "git-status", "git-diff", "git-checkpoint",
             "server", "api-test", "pip-install", "run-analysis", "run-notebook", "render-report"}

    def test_examples_validate(self):
        found = {path.stem: path for path in self.EXAMPLES.glob("*.json")}
        self.assertEqual(set(found), self.NAMES)
        for name, path in sorted(found.items()):
            with self.subTest(example=name):
                descriptor = json.loads(path.read_text())
                self.assertEqual(commands.validate(descriptor), descriptor)
                self.assertEqual(descriptor["name"], name)
                if Path(descriptor["program"]).name == "git":
                    self.assertNotIn("push", descriptor["argv"])
                self.assertFalse(descriptor["program"].startswith(("/Users/", "/home/")), "examples stay portable")

    def test_network_and_process_examples(self):
        def load(name):
            return json.loads((self.EXAMPLES / (name + ".json")).read_text())
        server, api, pip = load("server"), load("api-test"), load("pip-install")
        self.assertIs(server["background"], True)
        self.assertEqual(server["listen_ports"], [8765])
        self.assertNotIn("allowed_hosts", server)
        self.assertNotIn("background", api)
        self.assertNotIn("allowed_hosts", api)
        self.assertNotIn("listen_ports", api)
        self.assertEqual(api["connect_ports"], server["listen_ports"], "the test command declares the port it reaches")
        self.assertEqual(pip["allowed_hosts"], ["pypi.org", "files.pythonhosted.org"])
        self.assertNotIn("listen_ports", pip)
        self.assertNotIn("background", pip)
        # The test command reaches the server only on its declared port: connect_ports and its URL pattern name it.
        pattern = re.compile(api["arguments"]["url"]["pattern"])
        self.assertTrue(pattern.fullmatch("http://127.0.0.1:8765/health"))
        self.assertFalse(pattern.fullmatch("http://127.0.0.1:9000/health"))
        self.assertFalse(pattern.fullmatch("http://example.org/"))

    def test_python_examples_isolate_workspace(self):
        """An interpreter given a module (-m) or a relative script reads the working directory (the workspace)
        first unless isolated, so every Python example that does not run workspace code passes -I first."""
        checked = []
        for path in sorted(self.EXAMPLES.glob("*.json")):
            descriptor = json.loads(path.read_text())
            if not Path(descriptor["program"]).name.startswith("python") or descriptor["runs_workspace_code"]:
                continue
            checked.append(path.stem)
            with self.subTest(example=path.stem):
                argv = descriptor["argv"]
                self.assertIn("-I", argv)
                first = next((i for i, value in enumerate(argv) if value == "-m" or not value.startswith("-")), len(argv))
                self.assertLess(argv.index("-I"), first, "-I must come before -m or the script")
        self.assertEqual(checked, ["pip-install", "render-report", "xlsx"])
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / "pip").mkdir()
            (Path(temp) / "pip" / "__init__.py").write_text("")
            (Path(temp) / "pip" / "__main__.py").write_text("print('workspace code ran')\n")
            plain = subprocess.run([sys.executable, "-m", "pip", "--version"], cwd=temp, capture_output=True, text=True, timeout=60)
            isolated = subprocess.run([sys.executable, "-I", "-m", "pip", "--version"], cwd=temp, capture_output=True,
                                      text=True, timeout=60)
        self.assertIn("workspace code ran", plain.stdout, "without -I the working directory shadows pip")
        self.assertNotIn("workspace code ran", isolated.stdout)

    def test_csv_to_xlsx_writes_a_workbook(self):
        import zipfile
        with tempfile.TemporaryDirectory() as temp:
            source, target = Path(temp) / "people.csv", Path(temp) / "people.xlsx"
            source.write_text("name,age\nAda,36\n\"Lovelace, A.\",<b>&\n", encoding="utf-8")
            done = subprocess.run([sys.executable, "-I", str(self.EXAMPLES / "csv_to_xlsx.py"), str(source), str(target)],
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(done.returncode, 0, done.stderr)
            with zipfile.ZipFile(target) as book:
                self.assertIsNone(book.testzip())
                names = set(book.namelist())
                self.assertIn("xl/worksheets/sheet1.xml", names)
                self.assertIn("[Content_Types].xml", names)
                sheet = book.read("xl/worksheets/sheet1.xml").decode()
            self.assertIn("Lovelace, A.", sheet)
            self.assertIn("&lt;b&gt;&amp;", sheet)
            self.assertIn("<v>36</v>", sheet)


if __name__ == "__main__":
    print("sandbox:", KIND or "none (sandboxed tests skipped)", file=sys.stderr)
    unittest.main()
