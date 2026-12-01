"""Background process supervision (Task 7): the finish gate, task end, max_seconds, the progress guard for
empty polls, the stop control, continuation tasks and crash handling (lost processes, never an uncertain start)."""
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
import test_assistant as old
from framex_agents import commands
from framex_agents.assistant import create_assistant
from framex_agents.runtime import run, stop_task
from test_commands_crash import alive
from test_commands_policy import BINARY, run_action
import test_processes_policy as policy
from test_processes_policy import QUICK, SANDBOXED, TICKS, descriptor, poll_action, start_action, stop_action

FINISH_GATE = "Stop the running background processes first, or explain why they must keep running"
# Writes its own PID (the shell execs into sleep, so the PID stays) for the "process gone" checks.
BGNAP = descriptor("bgnap", ["-c", "echo $$ > bg.pid; exec /bin/sleep 30"], background=True)
LIMITED = descriptor("limited", ["-c", "echo $$ > bg.pid; exec /bin/sleep 30"], background=True, max_seconds=2)
STUBBORN = descriptor("stubborn", ["-c", "trap '' TERM; echo $$ > bg.pid; while :; do sleep 0.2; done"], background=True)
WAIT = descriptor("wait", ["-c", "sleep 4"])
SLOW = descriptor("slow", ["-c", "sleep 5"])
HANG = descriptor("hang", ["-c", "touch a; exec /bin/sleep 30"], timeout=60)


def blocked(text="Cannot continue."):
    return {"kind": "blocked", "text": text}


class SupervisionTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    register = policy.ProcessTests.register
    no_uncertain = policy.ProcessTests.no_uncertain
    replies = policy.BackgroundTests.replies
    feedback = policy.BackgroundTests.feedback
    rows = policy.BackgroundTests.rows

    def pid(self):
        deadline = time.monotonic() + 10
        path = self.workspace / "bg.pid"
        while not (path.exists() and path.read_text().strip()):
            self.assertLess(time.monotonic(), deadline, "the background process never wrote its PID")
            time.sleep(0.02)
        value = int(path.read_text())
        self.addCleanup(lambda: alive(value) and os.kill(value, signal.SIGKILL))
        return value

    def gone(self, pid, seconds=3):
        deadline = time.monotonic() + seconds
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(alive(pid), f"process {pid} still runs after {seconds} s")

    def ends(self, task):
        """command_run events of the task's background processes, in journal order."""
        return [json.loads(r[0]) for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='command_run' ORDER BY seq", (task,))
            if json.loads(r[0]).get("process")]

    @SANDBOXED
    def test_finish_with_running_process_rejected(self):
        self.register(BGNAP)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace,
                                fixture=[old.first(start_action("bgnap")), old.finish(), stop_action("p1"), old.finish()],
                                allow_commands=["bgnap"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(self.feedback(task), [FINISH_GATE])
        self.assertEqual(len(self.calls(task, "_praxis_audit")), 1, "the rejected finish is never audited")
        self.assertEqual([r["state"] for r in self.rows(task)], ["stopped"])
        self.assertEqual([e["reason"] for e in self.ends(task)], ["stop"])

    @SANDBOXED
    def test_task_end_stops_processes(self):
        self.register(BGNAP, QUICK)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace,
                                fixture=[old.first(start_action("bgnap")), run_action("quick"),
                                         blocked("The server must stay up, but the task ends here.")],
                                allow_commands=["bgnap", "quick"])
        spool_dir = commands.state_dir(self.db) / "spool" / task
        result = self.run_task(task)
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(self.feedback(task), [])
        self.gone(self.pid(), 0.5)
        [row] = self.rows(task)
        self.assertEqual(row["state"], "stopped")
        self.assertIsNotNone(row["ended"])
        [end] = self.ends(task)
        self.assertEqual((end["process"], end["reason"]), ("p1", "task ended"))
        summary = [json.loads(r[0]) for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='processes_ended'", (task,))]
        self.assertEqual(summary, [{"processes": [{"process": "p1", "state": "stopped", "reason": "task ended"}]}])
        self.assertFalse(spool_dir.exists(), "the task's spool files (the run's and the process's) are removed")
        self.no_uncertain(task)

    @SANDBOXED
    def test_task_end_records_process_that_ignores_sigterm(self):
        """A process that ignores SIGTERM needs SIGKILL after 2 s; the engine waits 2 s for the host. The row
        ends stopped or, when the host was ended first, lost; never running, and the process is gone."""
        self.register(STUBBORN)
        task = create_assistant(self.db, "Stubborn", BINARY, self.workspace,
                                fixture=[old.first(start_action("stubborn")), blocked()], allow_commands=["stubborn"])
        self.assertEqual(self.run_task(task)["status"], "blocked")
        self.gone(self.pid(), 3)
        [row] = self.rows(task)
        self.assertEqual(row["state"], "stopped", "end_task kills after a short grace, before the engine ends the host")
        [end] = self.ends(task)
        self.assertEqual(end["reason"], "task ended")

    @SANDBOXED
    def test_max_seconds_enforced(self):
        self.register(LIMITED, WAIT)
        task = create_assistant(self.db, "Limited", BINARY, self.workspace,
                                fixture=[old.first(start_action("limited")), run_action("wait"), poll_action("p1"),
                                         old.finish()],
                                allow_commands=["limited", "wait"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(self.feedback(task), [])
        poll = self.replies(task, "_praxis_poll")[0]
        self.assertIn(poll["output"]["state"], ("stopped", "exited"), poll)
        self.assertEqual(poll["evidence"]["reason"], "max_seconds")
        [end] = self.ends(task)
        self.assertEqual(end["reason"], "max_seconds")
        self.assertLessEqual(end["seconds"], 5.0)
        self.assertIn(self.rows(task)[0]["state"], ("stopped", "exited"))

    @SANDBOXED
    def test_three_empty_polls_stall(self):
        self.register(BGNAP)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace,
                                fixture=[old.first(start_action("bgnap")), poll_action("p1"), poll_action("p1"),
                                         poll_action("p1"), stop_action("p1"), old.finish()],
                                allow_commands=["bgnap"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "repair_stalled", result)
        self.assertEqual(len(self.calls(task, "_praxis_poll")), 3)
        self.assertEqual([r["state"] for r in self.rows(task)], ["stopped"])
        self.assertEqual([e["reason"] for e in self.ends(task)], ["task ended"])

    @SANDBOXED
    def test_empty_polls_that_are_not_consecutive_do_not_stall(self):
        self.register(BGNAP, QUICK)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace,
                                fixture=[old.first(start_action("bgnap")), poll_action("p1"), poll_action("p1"),
                                         run_action("quick"), poll_action("p1"), stop_action("p1"), old.finish()],
                                allow_commands=["bgnap", "quick"])
        self.assertEqual(self.run_task(task)["status"], "completed")
        self.assertEqual(len(self.calls(task, "_praxis_poll")), 3)

    @SANDBOXED
    def test_polls_with_new_output_do_not_stall(self):
        self.register(TICKS, WAIT)
        task = create_assistant(self.db, "Ticks", BINARY, self.workspace,
                                fixture=[old.first(start_action("ticks")), run_action("wait"), poll_action("p1"),
                                         run_action("wait"), poll_action("p1"), poll_action("p1"), stop_action("p1"),
                                         old.finish()],
                                allow_commands=["ticks", "wait"])
        self.assertEqual(self.run_task(task)["status"], "completed")

    @SANDBOXED
    def test_stop_allowed_in_completion_reserve(self):
        self.register(BGNAP)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace, steps=4,
                                fixture=[old.first(start_action("bgnap")), {"kind": "list", "path": "."},
                                         stop_action("p1"), old.finish()],
                                allow_commands=["bgnap"])
        result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(self.feedback(task), [])
        self.assertEqual(self.replies(task, "_praxis_stop")[0]["output"]["state"], "stopped")

    @SANDBOXED
    def test_continuation_inherits_no_process(self):
        self.register(BGNAP)
        parent = create_assistant(self.db, "Nap", BINARY, self.workspace,
                                  fixture=[old.first(start_action("bgnap")), blocked()], allow_commands=["bgnap"])
        self.assertEqual(self.run_task(parent)["status"], "blocked")
        child = create_assistant(self.db, "Poll it", BINARY, self.workspace, parent=parent,
                                 fixture=[old.first(poll_action("p1")), stop_action("p1"), old.finish()],
                                 allow_commands=["bgnap"])
        self.assertEqual(self.run_task(child)["status"], "completed")
        self.assertEqual(self.feedback(child), ["Choose a process started in this task."] * 2)
        self.assertEqual(self.rows(child), [])
        self.assertEqual([r["state"] for r in self.rows(parent)], ["stopped"])

    @SANDBOXED
    def test_stop_control_cancels_background(self):
        self.register(BGNAP, SLOW)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace,
                                fixture=[old.first(start_action("bgnap")), run_action("slow"), old.finish()],
                                allow_commands=["bgnap", "slow"])
        done = threading.Event()

        def stopper():
            control = sqlite3.connect(self.path, timeout=10)
            try:
                deadline = time.monotonic() + 30
                while not done.is_set() and time.monotonic() < deadline:
                    pending = [json.loads(r[0])["tool"] for r in control.execute(
                        "SELECT request FROM calls WHERE task=? AND reply IS NULL", (task,))]
                    if "_praxis_run" in pending:
                        with control:
                            stop_task(control, task, "user stop")
                        return
                    time.sleep(0.02)
            finally:
                control.close()
        thread = threading.Thread(target=stopper)
        thread.start()
        try:
            result = self.run_task(task)
        finally:
            done.set()
            thread.join()
        self.assertEqual(result["status"], "execution_stopped", result)
        self.no_uncertain(task)
        self.gone(self.pid(), 0.5)
        self.assertTrue(self.replies(task, "_praxis_run")[0]["evidence"].get("cancelled"))
        [row] = self.rows(task)
        self.assertEqual(row["state"], "stopped")
        [end] = self.ends(task)
        self.assertEqual(end["reason"], "stop control")
        self.assertFalse((commands.state_dir(self.db) / "spool" / task).exists())

    @SANDBOXED
    def test_stop_control_between_calls_waits_for_host(self):
        """A stop with no pending run, start or stop: the service path waits for the host to record the
        running process instead of killing the engine at once."""
        self.register(BGNAP)
        task = create_assistant(self.db, "Nap", BINARY, self.workspace,
                                fixture=[old.first(start_action("bgnap"))] + [{"kind": "list", "path": "."}] * 8
                                + [stop_action("p1"), old.finish()],
                                allow_commands=["bgnap"])
        done = threading.Event()

        def stopper():
            control = sqlite3.connect(self.path, timeout=10)
            try:
                deadline = time.monotonic() + 30
                while not done.is_set() and time.monotonic() < deadline:
                    started = [r[0] for r in control.execute(
                        "SELECT reply FROM calls WHERE task=? AND request LIKE '%_praxis_start%'", (task,))]
                    # Stop only once the process has written its PID: a stop that lands before the
                    # shell's first line kills it before bg.pid exists, and pid() then waits in vain.
                    written = (self.workspace / "bg.pid").exists() and (self.workspace / "bg.pid").read_text().strip()
                    if started and started[0] is not None and written:
                        with control:
                            stop_task(control, task, "user stop")
                        return
                    time.sleep(0.005)
            finally:
                control.close()
        thread = threading.Thread(target=stopper)
        thread.start()
        try:
            result = self.run_task(task)
        finally:
            done.set()
            thread.join()
        self.assertEqual(result["status"], "execution_stopped", result)
        self.no_uncertain(task)
        self.gone(self.pid(), 0.5)
        self.assertEqual([r["state"] for r in self.rows(task)], ["stopped"])
        self.assertEqual([e["reason"] for e in self.ends(task)], ["stop control"])


class CleanupTests(unittest.TestCase):
    """Review fixes: independent cleanup after run, no double end record, summaries of lost rows."""
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task
    register = policy.ProcessTests.register
    direct = policy.ReviewFixTests.direct

    def test_cleanup_failure_keeps_the_result(self):
        from unittest import mock
        self.register(QUICK)
        task = create_assistant(self.db, "Quick", BINARY, self.workspace,
                                fixture=[old.first(run_action("quick")), old.finish()], allow_commands=["quick"])
        with mock.patch.object(commands, "remove_spools", side_effect=OSError("disk gone")):
            result = self.run_task(task)
        self.assertEqual(result["status"], "completed", result)
        failures = [json.loads(r[0]) for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='cleanup_failed'", (task,))]
        self.assertEqual([f["step"] for f in failures], ["remove_spools"])

    @SANDBOXED
    def test_settle_never_overwrites_a_recorded_end(self):
        from framex_agents import processes
        self.register(policy.NAP)
        row, config = self.direct("nap")
        processes.start(self.db, row, config, "start-a", {"command": "nap", "arguments": "{}"})
        with self.db:
            self.db.execute("UPDATE background_processes SET state='lost' WHERE task=?", (row["id"],))
        processes.stop(self.db, row, config, "stop-a", {"process": "p1"})
        self.assertEqual(self.db.execute("SELECT state FROM background_processes WHERE task=?", (row["id"],)).fetchone()[0], "lost")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE task=? AND kind='command_run'", (row["id"],)).fetchone()[0], 0)

    def test_rows_lost_after_the_host_are_summarized(self):
        from framex_agents import processes
        self.register(policy.NAP)
        row, _ = self.direct("nap")
        with self.db:
            self.db.execute("INSERT INTO background_processes VALUES(?,?,?,?,?,?,NULL,NULL,NULL,0,0)",
                            (row["id"], "p1", "start-a", "nap", time.time(), "running"))
        self.assertEqual(processes.after_host(self.db, row["id"]), 1)
        summary = [json.loads(r[0]) for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='processes_ended'", (row["id"],))]
        self.assertEqual(summary, [{"processes": [{"process": "p1", "state": "lost", "reason": "task ended"}]}])


class CrashTests(unittest.TestCase):
    """kill -9 of the agent while a background process runs: the process ends, the start stays answered,
    and a later run marks the process lost and journals what changed since its start."""
    setUp = old.HybridTests.setUp
    register = policy.ProcessTests.register
    env = policy.ProcessTests.env
    pid = SupervisionTests.pid
    gone = SupervisionTests.gone

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY), *args],
                              capture_output=True, text=True, env=self.env(), cwd=ROOT / "src", timeout=120)

    def retried(self, *args):
        """The orphaned engine and host may hold the lease for a moment after the kill."""
        deadline = time.monotonic() + 15
        while True:
            result = self.cli(*args)
            if "temporarily unavailable" not in result.stderr or time.monotonic() > deadline:
                return result
            time.sleep(0.1)

    def crash(self, whole_tree):
        task, tools = self.kill(whole_tree)
        reply = self.root / "reply.json"
        reply.write_text(json.dumps({"ok": False, "error": "the agent was killed during the run"}))
        resolved = self.retried("resolve", task, tools["_praxis_run"]["name"], "--reply", str(reply), "--reason", "crash test")
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        again = self.retried("run", task)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        polls = [json.loads(r["reply"]) for r in self.db.execute("SELECT request, reply FROM calls WHERE task=?", (task,))
                 if json.loads(r["request"])["tool"] == "_praxis_poll"]
        self.assertEqual([p["output"]["state"] for p in polls], ["lost"])
        self.assert_lost(task)

    def assert_lost(self, task):
        self.assertEqual(self.db.execute("SELECT state FROM background_processes WHERE task=?", (task,)).fetchone()[0], "lost")
        ends = [json.loads(r[0]) for r in self.db.execute(
            "SELECT payload FROM events WHERE task=? AND kind='command_run' ORDER BY seq", (task,))
            if json.loads(r[0]).get("process")]
        self.assertEqual(len(ends), 1, ends)
        self.assertTrue(ends[0]["lost"] and ends[0]["tainted"])
        self.assertIn("late.txt", [item["path"] for item in ends[0]["changed"]])
        self.assertIn("late.txt", commands.model_authored(self.db, self.workspace),
                      "changes during a lost process's lifetime count as model work")

    def kill(self, whole_tree):
        self.register(BGNAP, HANG)
        fixture = self.root / "fixture.json"
        fixture.write_text(json.dumps([old.first(start_action("bgnap")), run_action("hang"), poll_action("p1"),
                                       old.finish()]))
        process = subprocess.Popen(
            [sys.executable, "-m", "framex_agents", "--db", str(self.path), "--binary", str(BINARY), "ask", "Nap",
             "--workspace", str(self.workspace), "--fixture", str(fixture), "--allow-command", "bgnap",
             "--allow-command", "hang"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env(),
            cwd=ROOT / "src")
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        self.addCleanup(lambda: process.poll() is None and (process.kill(), process.wait()))
        task = process.stdout.readline().strip().removeprefix("Task: ")
        background = self.pid()
        deadline = time.monotonic() + 30
        while not (self.workspace / "a").exists():
            self.assertIsNone(process.poll())
            self.assertLess(time.monotonic(), deadline, "the foreground run never started")
            time.sleep(0.02)
        (self.workspace / "late.txt").write_text("written while the process ran\n")
        if whole_tree:
            rows = self.db.execute("SELECT payload FROM events WHERE task=? AND kind='process_started'", (task,)).fetchall()
            os.killpg(json.loads(rows[-1][0])["pid"], signal.SIGKILL)  # engine and host: only watchdogs remain
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=10)
        self.gone(background, 3)
        calls = self.db.execute("SELECT name, request, reply FROM calls WHERE task=?", (task,)).fetchall()
        tools = {json.loads(r["request"])["tool"]: r for r in calls}
        self.assertIsNotNone(tools["_praxis_start"]["reply"], "the start reply exists: never uncertain")
        self.assertEqual([json.loads(r["request"])["tool"] for r in calls if r["reply"] is None], ["_praxis_run"])
        return task, tools

    @SANDBOXED
    def test_crash_marks_lost_no_uncertain_start(self):
        self.crash(whole_tree=True)

    @SANDBOXED
    def test_crash_of_supervisor_only_records_lost(self):
        self.crash(whole_tree=False)

    @SANDBOXED
    def test_refused_run_after_crash_records_lost(self):
        """A task that is never resumed: the refused run (uncertain action) still records the lost process."""
        task, _ = self.kill(whole_tree=True)
        refused = self.retried("run", task)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("uncertain action", refused.stderr)
        self.assert_lost(task)

    @SANDBOXED
    def test_stopped_task_after_crash_records_lost(self):
        """The user stops (abandons) the crashed task: the refused run records the lost process."""
        task, _ = self.kill(whole_tree=True)
        with self.db:
            stop_task(self.db, task, "abandoned after a crash")
        refused = self.retried("run", task)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("task was stopped", refused.stderr)
        self.assert_lost(task)

    @SANDBOXED
    def test_service_recovery_records_lost(self):
        """A service that died while a task's host held a background process records it lost on recovery."""
        from framex_agents.service import Service
        task, _ = self.kill(whole_tree=True)
        config = {"alice": {"workspace": str(self.workspace), "allow_write": False,
                            "allow_memory_write": False, "memories": [], "skills": []}}
        os.environ["PRAXIS_TEST_ALICE"] = "a" * 40
        self.addCleanup(os.environ.pop, "PRAXIS_TEST_ALICE", None)
        service = Service(self.path, BINARY, config, fixtures={"Hello": [old.finish()]})
        service.submit("alice", {"idempotency_key": "one", "request": "Hello"})
        with service.connect() as db, db:
            db.execute("UPDATE service_messages SET state='running', task=?", (task,))
        service.close()
        Service(self.path, BINARY, config, fixtures={"Hello": [old.finish()]}).close()
        self.assert_lost(task)


if __name__ == "__main__":
    unittest.main()
