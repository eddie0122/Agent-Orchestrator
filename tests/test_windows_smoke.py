"""Real, unmocked Windows smoke checks.

These tests run only on native Windows (the Windows CI job). Every check exercises the
actual OS primitives: msvcrt locks, Win32 liveness, taskkill, os.replace, the process
table and the worker stop-file shutdown path.
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import compat, proc, worker  # noqa: E402


@unittest.skipUnless(sys.platform == "win32", "native Windows only")
class WindowsSmokeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.project = self.tmp / "proj"
        self.daemon_pid = None
        self._env = dict(os.environ)
        # A worker started here must act on the temporary project, not on the
        # real project an enclosing aaagent chat names via AAAGENT_PROJECT.
        os.environ.pop("AAAGENT_PROJECT", None)
        os.environ["AAAGENT_POLL_SECONDS"] = "0.2"
        os.environ["AAAGENT_USER_CONFIG"] = str(self.tmp / "no.toml")
        os.environ["NO_COLOR"] = "1"
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self._env)

    def tearDown(self):
        if self.daemon_pid:
            compat.kill_tree(self.daemon_pid)
            deadline = time.monotonic() + 5
            while compat.pid_alive(self.daemon_pid) and time.monotonic() < deadline:
                time.sleep(0.05)

    def test_try_lock_raises_when_another_process_holds_the_lock(self):
        path = self.tmp / "x.lock"
        path.touch()
        holder_script = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT / 'lib')!r})\n"
            "from aaagent import compat\n"
            f"with open({str(path)!r}, 'a+') as fh:\n"
            "    compat.lock(fh)\n"
            "    print('locked', flush=True)\n"
            "    sys.stdin.readline()\n"
            "    compat.unlock(fh)\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            with path.open("a+") as fh:
                with self.assertRaises(BlockingIOError):
                    compat.try_lock(fh)
        finally:
            try:
                holder.stdin.close()
            except OSError:
                pass
            compat.kill_tree(holder.pid)
            holder.wait(timeout=10)
            holder.stdout.close()

    def test_pid_alive_for_a_live_and_an_ended_child(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        try:
            self.assertTrue(compat.pid_alive(child.pid))
        finally:
            compat.kill_tree(child.pid)
            child.wait(timeout=10)
        self.assertFalse(compat.pid_alive(child.pid))
        self.assertFalse(compat.pid_alive(0))

    def test_kill_tree_ends_a_child_and_its_grandchild(self):
        pid_file = self.tmp / "grandchild.pid"
        script = (
            "import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
            "time.sleep(60)\n"
        )
        parent = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        grandchild = None
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not (
                    pid_file.is_file() and pid_file.read_text().strip()):
                time.sleep(0.02)
            self.assertTrue(pid_file.is_file(), "the grandchild never wrote its pid")
            grandchild = int(pid_file.read_text().strip())
            self.assertTrue(compat.pid_alive(grandchild))

            compat.kill_tree(parent.pid)
            parent.wait(timeout=10)
            deadline = time.monotonic() + 10
            while compat.pid_alive(grandchild) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(compat.pid_alive(grandchild), "the grandchild survived kill_tree")
        finally:
            compat.kill_tree(parent.pid)
            parent.wait(timeout=5)
            if grandchild is not None and compat.pid_alive(grandchild):
                compat.kill_tree(grandchild)

    def test_replace_over_an_existing_file(self):
        src, dst = self.tmp / "src.txt", self.tmp / "dst.txt"
        src.write_text("new", encoding="utf-8")
        dst.write_text("old", encoding="utf-8")
        compat.replace(src, dst)
        self.assertEqual(dst.read_text(encoding="utf-8"), "new")
        self.assertFalse(src.exists())

    def test_process_table_contains_this_process(self):
        procs, has_environ = proc.process_table()
        self.assertFalse(has_environ)
        self.assertIn(os.getpid(), [p.pid for p in procs])

    def test_process_table_reads_non_ascii_command_line(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                                  "한글 → é"])
        try:
            self.assertIn("한글 → é", proc.read_cmdline(child.pid))
            procs, _has_environ = proc.process_table()
            self.assertIn(child.pid, [p.pid for p in procs])
        finally:
            compat.kill_tree(child.pid)
            child.wait(timeout=10)

    def test_start_background_and_stop(self):
        self.project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pid = worker.start_background(self.project, "worker1")
        self.daemon_pid = pid
        self.assertEqual(worker.worker_pid(self.project, "worker1"), pid)
        self.assertTrue(compat.pid_alive(pid))

        self.assertTrue(worker.stop(self.project, "worker1"))
        deadline = time.monotonic() + 15
        while (worker.worker_pid(self.project, "worker1") or compat.pid_alive(pid)) \
                and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertIsNone(worker.worker_pid(self.project, "worker1"),
                          "the daemon did not stop within 15 s")
        self.assertFalse(compat.pid_alive(pid), "the daemon process survived stop")


if __name__ == "__main__":
    unittest.main()
