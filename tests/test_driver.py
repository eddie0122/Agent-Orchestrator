"""Background dispatch drivers: killing a follower must not stop the loop."""

import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import cli, driver, proc, tasks, worker  # noqa: E402
from aaagent.config import REVIEWER, Config, project_config_path  # noqa: E402

AAAGENT = ROOT / "bin" / "aaagent"
FAKE_OC = ROOT / "tests" / "fake_opencode.py"
FAKE_CLAUDE = ROOT / "tests" / "fake_claude.py"
PLAN = """---
task: x
worker:
---
# Goal
Append the model name to work.txt.
"""
REVIEWER_CFG = '[reviewer]\nmodel = "opencode-go/glm-5.3-flash"\n'
NAMES = ("worker1", "worker2", REVIEWER)


def wait_until(predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class DriverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.env_backup = dict(os.environ)
        # The driver markers belong to the driver process only. A caller (the shell, or a
        # suite run with AAAGENT_DRIVER=1) must not push these tests into driver mode.
        os.environ.pop("AAAGENT_DRIVER", None)
        os.environ.pop("AAAGENT_FOREGROUND", None)
        os.environ.update({
            "AAAGENT_OPENCODE_BIN": str(FAKE_OC),
            "AAAGENT_CLAUDE_BIN": str(FAKE_CLAUDE),
            "AAAGENT_USER_CONFIG": str(Path(self.tmp.name) / "none.toml"),
            "AAAGENT_PROJECT": str(self.project),
            "FAKE_OC_ARGS_LOG": str(Path(self.tmp.name) / "args.jsonl"),
            "FAKE_OC_FAIL": "", "FAKE_OC_NOREPORT": "", "FAKE_OC_REVIEW": "",
            "FAKE_OC_NOREVIEW": "", "FAKE_OC_REVIEW_SLEEP": "",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        self.git("init", "-q")
        (self.project / "README.md").write_text("hi\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")
        from aaagent import session
        session.init_project(self.project, Config.load(self.project))
        project_config_path(self.project).write_text(REVIEWER_CFG)
        self.procs = []
        self.driver_pids = []

    def tearDown(self):
        # Drivers start their own daemons, so match by project env rather than pid files.
        from aaagent import killer
        killer.kill_project(self.project, grace=1.0, close_window=False)
        for pid in self.driver_pids:
            if worker.pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        for proc in self.procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
        for proc in self.procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for name in NAMES:
            worker.stop(self.project, name)
        deadline = time.time() + 5
        while time.time() < deadline and any(worker.worker_pid(self.project, n) for n in NAMES):
            time.sleep(0.05)
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    # -- helpers -------------------------------------------------------------

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.project, check=True,
                              capture_output=True, text=True).stdout

    def new_task(self, title="add work"):
        task = tasks.create(self.project, title)
        task.plan.write_text(PLAN)
        return task

    def record(self, task):
        return json.loads(driver.driver_file(task).read_text())

    def spawn(self, args):
        proc = subprocess.Popen([sys.executable, str(AAAGENT), *args], cwd=self.project,
                                env=dict(os.environ), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(proc)
        return proc

    def run_aaagent(self, args, timeout=40):
        done = subprocess.run([sys.executable, str(AAAGENT), *args], cwd=self.project,
                              env=dict(os.environ), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout)
        return done.returncode, done.stdout + done.stderr

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    # -- the driver ----------------------------------------------------------

    def test_killing_the_follower_leaves_the_driver_running(self):
        os.environ["FAKE_OC_REVIEW_SLEEP"] = "1.0"   # keep the driver alive for the reattach
        task = self.new_task()
        follower = self.spawn(["dispatch", task.id])
        self.assertTrue(wait_until(lambda: driver.driver_file(task).is_file()
                                   and task.load().get("status") == "running"),
                        "the driver did not start the job")
        record = self.record(task)
        self.driver_pids.append(record["pid"])
        self.assertTrue(wait_until(lambda: "→ worker1" in driver.driver_log(task).read_text(
            errors="replace")))

        follower.send_signal(signal.SIGTERM)
        self.assertEqual(follower.wait(timeout=10), 130)
        self.assertTrue(worker.pid_alive(record["pid"]), "the driver must outlive its follower")
        out = driver.driver_log(task).read_text(errors="replace")
        self.assertIn("stopped following", follower.stdout.read() + out)

        # A new chat (or the user) attaches again: the loop finishes on its own.
        code, out = self.run_aaagent(["wait", task.id])
        self.assertEqual(code, 0, out)
        self.assertIn("✓ review round 1", out)
        self.assertEqual(task.load()["status"], "approved")
        self.assertTrue(wait_until(lambda: self.record(task).get("exit_code") == 0))
        self.assertEqual(self.record(task)["exit_code"], 0)

    def test_a_second_dispatch_attaches_instead_of_starting_another(self):
        task = self.new_task()
        first = self.spawn(["dispatch", task.id])
        self.assertTrue(wait_until(lambda: driver.driver_file(task).is_file()))
        record = self.record(task)
        self.driver_pids.append(record["pid"])

        code, out = self.run_aaagent(["dispatch", task.id, "--worker", "worker2"])
        self.assertEqual(code, 0, out)
        self.assertIn(f"already running in the background (pid {record['pid']}); following it",
                      out)
        self.assertIn("note: --worker/--force are ignored", out)
        self.assertEqual(self.record(task)["pid"], record["pid"])
        self.assertEqual(task.load()["status"], "approved")
        first.wait(timeout=10)

    def test_foreground_runs_in_process_without_a_driver(self):
        task = self.new_task()
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["dispatch", task.id, "--foreground"])
        self.assertEqual(code, 0, buf.getvalue())
        self.assertEqual(task.load()["status"], "approved")
        self.assertFalse(driver.driver_file(task).exists())

    def test_driver_markers_do_not_leak_into_its_children(self):
        env_file = Path(self.tmp.name) / "check-env.txt"
        project_config_path(self.project).write_text(
            REVIEWER_CFG + f'[check]\ncommand = "env > {shlex.quote(str(env_file))}"\n')
        task = self.new_task()
        proc = self.spawn(["dispatch", task.id])
        self.assertTrue(wait_until(lambda: driver.driver_file(task).is_file()
                                   and env_file.is_file(), timeout=20),
                        "the driver's check command did not run")
        self.driver_pids.append(self.record(task)["pid"])
        self.assertEqual(proc.wait(timeout=25), 0)
        text = env_file.read_text(errors="replace")
        self.assertNotIn("AAAGENT_DRIVER", text)
        self.assertNotIn("PYTHONUNBUFFERED", text)
        self.assertIn(f"AAAGENT_PROJECT={self.project}", text)

    def test_finish_accepts_only_the_drivers_own_pid(self):
        task = self.new_task()
        record = {"pid": os.getpid() + 100000, "started": "now", "task": task.id,
                  "log": str(driver.driver_log(task)), "offset": 0, "args": []}
        worker.write_json(driver.driver_file(task), record)
        driver.finish(task, 0)
        self.assertNotIn("exit_code", self.record(task))
        record["pid"] = os.getpid()
        worker.write_json(driver.driver_file(task), record)
        driver.finish(task, 7)
        self.assertEqual(self.record(task)["exit_code"], 7)

    def test_follow_skips_the_header_and_returns_the_recorded_code(self):
        task = self.new_task()
        log = driver.driver_log(task)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("--- dispatch started 00:00:00 ---\nhello from the driver\n")
        record = {"pid": os.getpid(), "started": "now", "task": task.id,
                  "log": str(log), "offset": 0, "args": []}
        worker.write_json(driver.driver_file(task), {**record, "exit_code": 3})
        buf = io.StringIO()
        self.assertEqual(driver.follow(task, record, out=buf), 3)
        self.assertIn("hello from the driver", buf.getvalue())
        self.assertNotIn("dispatch started", buf.getvalue())

    def test_follow_stops_after_the_timeout_while_the_driver_runs(self):
        task = self.new_task()
        log = driver.driver_log(task)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("--- dispatch started 00:00:00 ---\nstill working\n")
        record = {"pid": os.getpid(), "started": "now", "task": task.id,
                  "log": str(log), "offset": 0, "args": []}
        worker.write_json(driver.driver_file(task), record)
        # The record check `_matches` wants "dispatch <task>" on the command line, so hand
        # follow a live child process instead; it never signals it, only stops following.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 stdin=subprocess.DEVNULL)
        self.procs.append(child)
        buf = io.StringIO()
        started = time.monotonic()
        self.assertEqual(driver.follow(task, record, child, out=buf, timeout=0.5), 124)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("still working", buf.getvalue())
        self.assertIn("still running in the background", buf.getvalue())
        self.assertIsNone(child.poll(), "the follower must not touch the driver")

    def test_follow_returns_a_finished_code_even_with_timeout_zero(self):
        task = self.new_task()
        log = driver.driver_log(task)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("--- dispatch started 00:00:00 ---\nall done\n")
        record = {"pid": os.getpid(), "started": "now", "task": task.id,
                  "log": str(log), "offset": 0, "args": []}
        worker.write_json(driver.driver_file(task), {**record, "exit_code": 7})
        buf = io.StringIO()
        self.assertEqual(driver.follow(task, record, out=buf, timeout=0), 7)

    def test_dispatch_and_wait_stop_following_after_the_timeout(self):
        os.environ["FAKE_OC_REVIEW_SLEEP"] = "5.0"   # keep the driver alive past the timeout
        task = self.new_task()
        started = time.monotonic()
        code, out = self.run_aaagent(["dispatch", task.id, "--timeout", "1"], timeout=20)
        self.assertEqual(code, 124, out)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("still running in the background", out)
        record = self.record(task)
        self.driver_pids.append(record["pid"])
        self.assertTrue(worker.pid_alive(record["pid"]), "the driver must outlive its follower")

        code, out = self.run_aaagent(["wait", task.id, "--timeout", "1"], timeout=20)
        self.assertEqual(code, 124, out)
        self.assertIn("still running in the background", out)
        self.assertTrue(worker.pid_alive(record["pid"]))

    # -- the pid-reuse guard -------------------------------------------------

    def test_matches_accepts_a_dispatch_for_the_task(self):
        task_id = "001-x"
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "dispatch", task_id],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(child)
        self.assertTrue(wait_until(lambda: any(task_id in part
                                               for part in proc.read_cmdline(child.pid))),
                        "the child's command line was not readable")
        self.assertTrue(driver._matches(child.pid, task_id))
        self.assertFalse(driver._matches(child.pid, "999-other"))

    def test_matches_rejects_a_live_process_without_dispatch(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.procs.append(child)
        self.assertTrue(wait_until(lambda: bool(proc.read_cmdline(child.pid))),
                        "the child's command line was not readable")
        self.assertFalse(driver._matches(child.pid, "001-x"))

    def test_matches_falls_back_to_true_when_the_cmdline_is_unreadable(self):
        with mock.patch.object(driver.proc, "read_cmdline", return_value=[]):
            self.assertTrue(driver._matches(os.getpid(), "001-x"))

    # -- the CLI around it ---------------------------------------------------

    def test_stop_idle_leaves_a_worker_with_a_job_alone(self):
        job = {"id": "job-1", "task": "001-x", "phase": "implement", "round": 1,
               "worker": "worker1", "model": "opencode-go/deepseek-v4.1-flash",
               "agent": "aaagent-worker", "backend": "opencode", "prompt": "x",
               "timeout": 60, "log": str(self.tmp.name) + "/job.jsonl"}
        worker.start_background(self.project, "worker1")
        worker.start_background(self.project, "worker2")
        self.assertTrue(wait_until(lambda: worker.worker_pid(self.project, "worker1")
                                   and worker.worker_pid(self.project, "worker2")))
        # A daemon moves a .running.json left by a previous process back to the queue,
        # so claim the job only once the daemon is up.
        worker.write_json(worker.queue_dir(self.project, "worker1") / "job-1.running.json", job)
        code, out, err = self.cli("stop", "--idle")
        self.assertEqual(code, 0, err)
        self.assertIn("stopped worker2", out)
        self.assertIn("left running: worker1 (implement 001-x)", out)
        self.assertTrue(worker.worker_pid(self.project, "worker1"))
        self.assertTrue(wait_until(lambda: not worker.worker_pid(self.project, "worker2")))

    def test_workers_start_and_the_other_worker_actions(self):
        code, out, err = self.cli("workers", "start", "worker1", "worker2")
        self.assertEqual(code, 0, err)
        self.assertIn("worker1: up (pid ", out)
        self.assertIn("worker2: up (pid ", out)
        self.assertTrue(worker.worker_pid(self.project, "worker1"))
        self.assertTrue(worker.worker_pid(self.project, "worker2"))

        for argv in (["workers", "add", "opencode-go/kimi-k3", "--thinking", "high"],
                     ["workers", "default", "worker1"],
                     ["workers", "fallback", "worker2"],
                     ["workers", "remove", "worker3"]):
            code, out, err = self.cli(*argv)
            self.assertEqual(code, 0, f"{argv}: {err}")
        code, out, err = self.cli("workers", "--json")
        self.assertEqual(code, 0, err)
        names = [w["name"] for w in json.loads(out)["workers"]]
        self.assertEqual(names, ["worker1", "worker2"])

    def test_logs_follow_creates_a_missing_log(self):
        proc = self.spawn(["logs", "-f", "-n", "5", "worker2"])
        try:
            self.assertTrue(wait_until(lambda: worker.log_file(self.project, "worker2").is_file()))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
