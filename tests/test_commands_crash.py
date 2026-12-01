"""Crash safety: a run whose agent process dies stays uncertain, is never repeated, its sandboxed
processes end, and resolve shows what the run changed since the intention."""
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
from framex_agents import command_runner, commands
from framex_agents.runtime import database
from test_commands_policy import BINARY, run_action

HANG = {"version": commands.VERSION, "name": "hang", "description": "Mark the workspace, then wait.",
        "program": "/bin/sh", "argv": ["-c", "echo $$ > pid.txt; echo x >> runs.log; touch a; exec /bin/sleep 30"],
        "arguments": {}, "runs_workspace_code": False, "timeout_seconds": 60, "output_bytes": 4096}


def stop(process):
    if process.poll() is None:
        process.kill()
    process.wait()


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


SANDBOXED = unittest.skipIf(command_runner.sandbox_kind() is None, "no sandbox tool")


@SANDBOXED
class CrashTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace = self.root / "files"
        self.workspace.mkdir()
        (self.workspace / "notes.txt").write_text("notes")
        self.path = self.root / "state" / "state.sqlite"
        with database(self.path) as db:
            descriptor = self.root / "hang.json"
            descriptor.write_text(json.dumps(HANG))
            commands.register(db, descriptor)
        db.close()
        self.env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY), *args],
                              capture_output=True, text=True, env=self.env, cwd=ROOT / "src", timeout=60)

    def start_and_kill(self, whole_tree=False):
        fixture = self.root / "fixture.json"
        fixture.write_text(json.dumps([old.first(run_action("hang")), old.finish()]))
        process = subprocess.Popen(
            [sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY), "ask", "Run it",
             "--workspace", str(self.workspace), "--fixture", str(fixture), "--allow-command", "hang"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env, cwd=ROOT / "src")
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        self.addCleanup(stop, process)
        task = process.stdout.readline().strip().removeprefix("Task: ")
        deadline = time.monotonic() + 30
        while not (self.workspace / "a").exists() or not (self.workspace / "pid.txt").read_text().strip():
            self.assertIsNone(process.poll(), process.stderr.read() if process.poll() is not None else "")
            self.assertLess(time.monotonic(), deadline, "the command never started")
            time.sleep(0.02)
        child = int((self.workspace / "pid.txt").read_text())
        self.addCleanup(lambda: alive(child) and os.kill(child, signal.SIGKILL))
        engine = None
        if whole_tree:
            with sqlite3.connect(self.path) as db:
                rows = db.execute("SELECT payload FROM events WHERE task=? AND kind='process_started'", (task,)).fetchall()
            engine = json.loads(rows[-1][0])["pid"]
        if engine is not None:
            os.killpg(engine, signal.SIGKILL)  # engine and host first: only the watchdog is left to end the run
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
        killed = time.monotonic()
        while alive(child) and time.monotonic() - killed < 3:
            time.sleep(0.02)
        self.assertFalse(alive(child), "the sandboxed child survived the agent process by more than 3 s")
        return task

    def retried(self, *args):
        """The orphaned engine and host still hold the lease for a moment after the kill."""
        deadline = time.monotonic() + 15
        while True:
            result = self.cli(*args)
            if "temporarily unavailable" not in result.stderr or time.monotonic() > deadline:
                return result
            time.sleep(0.1)

    def assert_uncertain_once(self, task):
        result = self.retried("run", task)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("uncertain action; inspect and resolve explicitly", result.stderr)
        self.assertEqual((self.workspace / "runs.log").read_text(), "x\n")
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT request, reply FROM calls WHERE task=?", (task,)).fetchall()
        runs = [reply for request, reply in rows if json.loads(request)["tool"] == "_praxis_run"]
        self.assertEqual(runs, [None])

    def test_kill_during_run_leaves_uncertain_and_no_repeat(self):
        self.assert_uncertain_once(self.start_and_kill())

    def test_kill_of_whole_agent_tree_ends_sandboxed_child(self):
        self.assert_uncertain_once(self.start_and_kill(whole_tree=True))

    def test_resolve_shows_changes_since_intention(self):
        task = self.start_and_kill()
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT name, request FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchall()
        call = [name for name, request in rows if json.loads(request)["tool"] == "_praxis_run"][0]
        (self.workspace / "notes.txt").write_text("changed later")
        reply = self.root / "reply.json"
        reply.write_text(json.dumps({"ok": False, "error": "interrupted by a crash"}))
        result = self.retried("resolve", task, call, "--reply", str(reply), "--reason", "agent was killed")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertIn("created a", lines)
        self.assertIn("created runs.log", lines)
        self.assertIn("changed notes.txt", lines)
        with sqlite3.connect(self.path) as db:
            self.assertIsNotNone(db.execute("SELECT reply FROM calls WHERE task=? AND name=?", (task, call)).fetchone()[0])
        again = self.cli("resolve", task, call, "--reply", str(reply), "--reason", "twice")
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("no uncertain action", again.stderr)
        self.assertNotIn("Workspace changes", again.stdout)


    def test_resolve_validates_reply_and_counts_the_difference_as_model_work(self):
        # Final review M3: an ok reply must match the catalog; the difference resolve journals for a
        # run counts as tainted run effects in provenance.
        task = self.start_and_kill()
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT name, request FROM calls WHERE task=? AND reply IS NULL", (task,)).fetchall()
        call = [name for name, request in rows if json.loads(request)["tool"] == "_praxis_run"][0]
        reply = self.root / "reply.json"
        reply.write_text(json.dumps({"ok": True, "output": {"exit_code": 0}}))
        refused = self.retried("resolve", task, call, "--reply", str(reply), "--reason", "guess")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("does not match the tool manifest", refused.stderr)
        with sqlite3.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT reply FROM calls WHERE task=? AND name=?", (task, call)).fetchone()[0])
        reply.write_text(json.dumps({"ok": False, "error": "interrupted by a crash"}))
        result = self.retried("resolve", task, call, "--reply", str(reply), "--reason", "agent was killed")
        self.assertEqual(result.returncode, 0, result.stderr)
        with database(self.path) as db:
            authored = commands.model_authored(db, self.workspace)
            payload = json.loads(db.execute("SELECT payload FROM events WHERE task=? AND kind='operator_resolution'",
                                            (task,)).fetchone()[0])
        db.close()
        self.assertEqual(sorted(item["path"] for item in payload["tainted_changes"]), ["a", "pid.txt", "runs.log"])
        # "a" is empty and therefore exempt; notes.txt was not changed by the run.
        self.assertEqual(authored, ["pid.txt", "runs.log"])

class WatchdogTests(unittest.TestCase):
    def group(self):
        process = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        self.addCleanup(stop, process)
        return process

    def wait_dead(self, process, seconds=3):
        deadline = time.monotonic() + seconds
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        return process.poll() is not None

    def test_runner_pipe_eof_kills_group(self):
        target, temp = self.group(), tempfile.mkdtemp(prefix="framex-run-")
        guard, write_end = command_runner.watchdog(target.pid, temp, temp, time.time(), None)
        self.addCleanup(stop, guard)
        os.close(write_end)  # what the kernel does when the runner dies
        self.assertTrue(self.wait_dead(target))
        guard.wait(timeout=10)
        self.assertFalse(os.path.exists(temp))

    def test_lifeline_eof_kills_group(self):
        target, temp = self.group(), tempfile.mkdtemp(prefix="framex-run-")
        self.addCleanup(lambda: Path(temp).exists() and os.rmdir(temp))
        read_end, write_end = os.pipe()
        os.set_blocking(read_end, False)
        guard = command_runner.watchdog(target.pid, temp, temp, time.time(), read_end)
        self.addCleanup(stop, guard[0])
        self.addCleanup(os.close, guard[1])
        os.close(read_end)
        os.close(write_end)
        self.assertTrue(self.wait_dead(target))

    def test_disarm_leaves_group_alone(self):
        target, temp = self.group(), tempfile.mkdtemp(prefix="framex-run-")
        self.addCleanup(os.rmdir, temp)
        command_runner.disarm(command_runner.watchdog(target.pid, temp, temp, time.time(), None))
        self.assertFalse(self.wait_dead(target, 0.5))


def probe(program, argv):
    descriptor = commands.validate({
        "version": commands.VERSION, "name": "probe", "description": "Test probe.", "program": program,
        "argv": list(argv), "arguments": {}, "runs_workspace_code": False, "timeout_seconds": 20, "output_bytes": 4096})
    return {"descriptor": descriptor, "sha256": commands.fingerprint(descriptor),
            "program_sha256": commands.program_hash(program)}


class RunnerGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve() / "files"
        self.workspace.mkdir()

    @SANDBOXED
    def test_exception_after_start_kills_run_and_disarms_watchdog(self):
        guards, real = [], command_runner.watchdog

        def recording(*args):
            guard = real(*args)
            guards.append(guard)
            return guard

        class Broken:
            @staticmethod
            def select(*args):
                raise OSError("injected failure while pumping output")
        argv = ["/bin/sh", "-c", "echo $$ > pid.txt; exec /bin/sleep 30"]
        with mock.patch.object(command_runner, "watchdog", recording), \
                mock.patch.object(command_runner, "select", Broken):
            with self.assertRaisesRegex(OSError, "injected"):
                command_runner.execute_run(probe("/bin/sh", argv[1:]), argv, self.workspace)
        self.assertEqual(len(guards), 1)
        process = guards[0][0]
        self.addCleanup(lambda: process.poll() is None and (process.kill(), process.wait()))
        self.assertIsNotNone(process.poll(), "the watchdog was left armed after an exception")
        deadline = time.monotonic() + 3
        while not (self.workspace / "pid.txt").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if (self.workspace / "pid.txt").exists():
            child = int((self.workspace / "pid.txt").read_text() or 0)
            while child and alive(child) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(child and alive(child), "the run's group survived the exception")

    @SANDBOXED
    def test_runner_death_before_go_never_starts_command(self):
        # The runner dies right after the sandbox process was forked, before the watchdog is armed.
        script = ("import os, sys\n"
                  "sys.path[:0] = sys.argv[3:]\n"
                  "from framex_agents import command_runner, commands\n"
                  "command_runner.watchdog = lambda *a: os._exit(9)\n"
                  "argv = ['/bin/sh', '-c', 'touch marker']\n"
                  "d = commands.validate({'version': commands.VERSION, 'name': 'probe', 'description': 'p',\n"
                  "    'program': '/bin/sh', 'argv': argv[1:], 'arguments': {}, 'runs_workspace_code': False,\n"
                  "    'timeout_seconds': 10, 'output_bytes': 4096})\n"
                  "spec = {'descriptor': d, 'sha256': commands.fingerprint(d), 'program_sha256': commands.program_hash('/bin/sh')}\n"
                  "command_runner.execute_run(spec, argv, sys.argv[1])\n")
        result = subprocess.run([sys.executable, "-c", script, str(self.workspace), "unused",
                                 str(ROOT / "src")], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 9, result.stderr)
        time.sleep(1.5)
        self.assertFalse((self.workspace / "marker").exists(), "the command ran although its runner died before go")

    def test_trampoline_waits_for_go(self):
        marker = self.workspace / "marker"
        for go in (False, True):
            read_end, write_end = os.pipe()
            command = command_runner.trampoline({}, ["/bin/sh", "-c", f"touch {marker}"], read_end)
            env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(self.workspace), "TMPDIR": str(self.workspace)}
            process = subprocess.Popen(command, pass_fds=(read_end,), env=env)
            os.close(read_end)
            if go:
                os.write(write_end, b"g")
            os.close(write_end)
            code = process.wait(timeout=10)
            self.assertEqual(marker.exists(), go)
            self.assertEqual(code, 0 if go else command_runner.GO_EXIT)


class ResolveEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "files"
        self.workspace.mkdir()
        self.db = database(self.root / "state.sqlite")
        self.addCleanup(self.db.close)
        with self.db:
            self.db.execute("INSERT INTO tasks VALUES('t','g','s','h','e',?,'[]',0)", (str(self.workspace),))

    def test_missing_snapshot_does_not_claim_the_run_never_started(self):
        changes, note = commands.changes_since_intention(self.db, "t", "c")
        self.assertIsNone(changes)
        self.assertEqual(note, "no pre-run snapshot was stored (the host died before the run started, "
                               "or the call predates snapshot recording)")

    def test_too_many_files_says_comparison_impossible(self):
        with self.db:
            self.db.execute("INSERT INTO run_snapshots VALUES('t','c','{}',0)")
        for name in ("a", "b", "c"):
            (self.workspace / name).write_text(name)
        with mock.patch.object(command_runner, "SNAPSHOT_LIMIT", 2):
            changes, note = commands.changes_since_intention(self.db, "t", "c")
        self.assertIsNone(changes)
        self.assertIn("more than 2 files", note)
        self.assertIn("comparison is impossible", note)
        self.assertNotIn("not started", note)


if __name__ == "__main__":
    unittest.main()
