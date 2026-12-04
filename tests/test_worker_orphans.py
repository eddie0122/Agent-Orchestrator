"""An idle worker daemon stops when its project's `.aaagent` folder has disappeared.

Daemons are started against temporary projects; when the temp folder goes away a daemon
must exit instead of polling forever (the orphaned-daemon bug).
"""

import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import worker  # noqa: E402

MODEL = "opencode-go/deepseek-v4.1-flash"


def wait_until(predicate, timeout=10.0, interval=0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def child_running(pid: int) -> bool:
    """Whether our own child `pid` is running, reaping it once it has exited.

    A just-exited child stays a zombie (and still answers `kill(pid, 0)`) until it is reaped,
    so the state is read from /proc as well.
    """
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        done = 0
    if done == pid:
        return False
    if not worker.pid_alive(pid):
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split()[2]
    except (OSError, IndexError):
        return True
    return state != "Z"


def kill_daemon(pid: int) -> None:
    """Never leave a daemon behind: SIGTERM, wait, then SIGKILL."""
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    if wait_until(lambda: not child_running(pid), timeout=5.0):
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    wait_until(lambda: not child_running(pid), timeout=5.0)


class ProjectGoneTest(unittest.TestCase):
    """The rate-limited check behind the exit."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.aaagent = self.project / ".aaagent"
        self.aaagent.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_false_while_the_folder_exists(self):
        self.assertFalse(worker._project_gone(self.project, [0.0]))

    def test_true_after_the_folder_is_removed(self):
        self.assertFalse(worker._project_gone(self.project, [0.0]))
        shutil.rmtree(self.aaagent)
        self.assertTrue(worker._project_gone(self.project, [0.0]))

    def test_within_the_interval_the_folder_is_not_checked_again(self):
        last = [0.0]
        with mock.patch.object(worker, "project_check_seconds", return_value=3600.0):
            self.assertFalse(worker._project_gone(self.project, last))
            shutil.rmtree(self.aaagent)
            # Still inside the interval: nothing was looked at, so no stale True/False.
            self.assertFalse(worker._project_gone(self.project, last))

    def test_an_unreadable_folder_counts_as_gone(self):
        with mock.patch.object(Path, "is_dir", side_effect=OSError("denied")):
            self.assertTrue(worker._project_gone(self.project, [0.0]))

    def test_the_interval_follows_the_poll_seconds_and_is_capped(self):
        with mock.patch.dict(os.environ, {"AAAGENT_POLL_SECONDS": "0.05"}):
            self.assertAlmostEqual(worker.project_check_seconds(), 0.2)
        with mock.patch.dict(os.environ, {"AAAGENT_POLL_SECONDS": "100"}):
            self.assertEqual(worker.project_check_seconds(), worker.PROJECT_CHECK_SECONDS)


class ServeStopsTest(unittest.TestCase):
    """`serve` returns from its idle loop once the project folder is removed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        (self.project / ".aaagent").mkdir()
        self.user_config = Path(self.tmp.name) / "user.toml"
        self.user_config.write_text(
            f'[workers.worker1]\nmodel = "{MODEL}"\n'
            f'[reviewer]\nmodel = "{MODEL}"\nparallel = 2\n')
        self.env_backup = dict(os.environ)
        os.environ.update({
            "AAAGENT_POLL_SECONDS": "0.05",
            "AAAGENT_USER_CONFIG": str(self.user_config),
            "AAAGENT_PROJECT": str(self.project),
        })

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def serve_in_thread(self, name: str) -> tuple[int | None, bool]:
        """Run an idle `serve`, delete `.aaagent`, and return (exit code, thread finished)."""
        started = threading.Event()

        def claim_none(project, worker_name):
            started.set()
            return None

        result: dict[str, int] = {}

        def target():
            result["code"] = worker.serve(self.project, name, quiet_wait=True)

        with mock.patch.object(worker, "claim", side_effect=claim_none), \
                mock.patch.object(worker, "_restart_if_code_changed"), \
                mock.patch.object(worker.signal, "signal"), \
                redirect_stdout(io.StringIO()):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            try:
                self.assertTrue(started.wait(timeout=3), "serve never reached its idle loop")
                shutil.rmtree(self.project / ".aaagent")
                thread.join(timeout=3)
            finally:
                thread.join(timeout=5)
        return result.get("code"), not thread.is_alive()

    def test_single_slot_daemon_stops(self):
        code, finished = self.serve_in_thread("worker1")
        self.assertTrue(finished, "serve kept running after its project folder was removed")
        self.assertEqual(code, 0)

    def test_pool_daemon_stops(self):
        self.assertEqual(worker.slots(worker.Config.load(self.project), "reviewer"), 2)
        code, finished = self.serve_in_thread("reviewer")
        self.assertTrue(finished, "the pool kept running after its project folder was removed")
        self.assertEqual(code, 0)


class BackgroundDaemonTest(unittest.TestCase):
    """A real daemon (as `dispatch` starts it) exits with its deleted project."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        (self.project / ".aaagent").mkdir()
        # `aaagent worker` calls session.init_project, which needs a git repository.
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        self.user_config = Path(self.tmp.name) / "user.toml"
        self.user_config.write_text(f'[workers.worker1]\nmodel = "{MODEL}"\n')
        self.env_backup = dict(os.environ)
        os.environ.update({
            "AAAGENT_POLL_SECONDS": "0.05",
            "AAAGENT_USER_CONFIG": str(self.user_config),
            "AAAGENT_PROJECT": str(self.project),
        })
        self.pid: int | None = None

    def tearDown(self):
        if self.pid is not None:
            kill_daemon(self.pid)
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def test_a_started_daemon_exits_when_its_project_is_removed(self):
        self.pid = worker.start_background(self.project, "worker1")
        try:
            self.assertTrue(wait_until(lambda: worker.worker_pid(self.project, "worker1")),
                            "the daemon never wrote its pid file")
            shutil.rmtree(self.project)
            self.assertTrue(wait_until(lambda: not child_running(self.pid), timeout=10.0),
                            "the daemon kept running after its project was deleted")
        finally:
            kill_daemon(self.pid)


if __name__ == "__main__":
    unittest.main()
