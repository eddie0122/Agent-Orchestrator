"""Platform differences in `aaagent.compat` and the Windows branch of `aaagent.proc`.

The POSIX tests run for real; the Windows branches are driven with a fake `msvcrt` module,
a patched `is_windows`, and patched Win32 query results.
"""

import errno
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import compat, proc  # noqa: E402


def wait_until(predicate, timeout=5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class LockPosixTest(unittest.TestCase):
    def test_two_processes_contend_for_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.lock"
            marker = Path(tmp) / "acquired"
            holder_script = (
                f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r})\n"
                "from aaagent import compat\n"
                f"with open({str(path)!r}, 'a+') as fh:\n"
                "    compat.lock(fh)\n"
                "    print('locked', flush=True)\n"
                "    sys.stdin.readline()\n"
                "    compat.unlock(fh)\n"
            )
            contender_script = (
                f"import sys; sys.path.insert(0, {str(ROOT / 'lib')!r})\n"
                "from aaagent import compat\n"
                f"with open({str(path)!r}, 'a+') as fh:\n"
                "    compat.lock(fh)\n"
                f"    open({str(marker)!r}, 'w').write('1')\n"
                "    sys.stdin.readline()\n"
                "    compat.unlock(fh)\n"
            )
            holder = subprocess.Popen([sys.executable, "-c", holder_script],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      text=True)
            contender = None
            try:
                self.assertEqual(holder.stdout.readline().strip(), "locked")
                with path.open("a+") as fh:
                    with self.assertRaises(BlockingIOError):
                        compat.try_lock(fh)
                contender = subprocess.Popen([sys.executable, "-c", contender_script],
                                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             text=True)
                time.sleep(0.3)
                self.assertFalse(marker.exists(), "the second process took a held lock")
                self.assertIsNone(contender.poll())
                holder.stdin.write("\n")
                holder.stdin.flush()
                holder.wait(timeout=10)
                self.assertTrue(wait_until(marker.exists),
                                "the second process did not get the lock after release")
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=5)
                if contender is not None and contender.poll() is None:
                    contender.kill()
                    contender.wait(timeout=5)

    def test_locked_context_manager_releases_on_exit_and_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.lock"
            with path.open("a+") as first:
                with compat.locked(first):
                    with path.open("a+") as second:
                        with self.assertRaises(BlockingIOError):
                            compat.try_lock(second)
                with path.open("a+") as third:
                    compat.try_lock(third)
                    compat.unlock(third)
            with path.open("a+") as fh:
                with self.assertRaises(RuntimeError):
                    with compat.locked(fh):
                        raise RuntimeError("boom")
                compat.try_lock(fh)
                compat.unlock(fh)


class ProcessPosixTest(unittest.TestCase):
    def test_pid_alive_for_a_live_and_a_finished_child(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 stdin=subprocess.DEVNULL)
        try:
            self.assertTrue(compat.pid_alive(child.pid))
        finally:
            child.terminate()
            child.wait(timeout=10)
        self.assertFalse(compat.pid_alive(child.pid))
        self.assertFalse(compat.pid_alive(0))
        self.assertFalse(compat.pid_alive(-1))

    def test_kill_tree_ends_a_child_and_its_grandchild(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "grandchild.pid"
            script = (
                "import subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
                "time.sleep(60)\n"
            )
            parent = subprocess.Popen([sys.executable, "-c", script],
                                      stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL,
                                      start_new_session=True)
            grandchild = None
            try:
                self.assertTrue(wait_until(
                    lambda: pid_file.is_file() and pid_file.read_text().strip()))
                grandchild = int(pid_file.read_text())
                self.assertTrue(wait_until(lambda: compat.pid_alive(grandchild)))
                compat.kill_tree(parent.pid, force=True)
                parent.wait(timeout=10)
                self.assertTrue(wait_until(lambda: not compat.pid_alive(grandchild)),
                                "the grandchild survived the group kill")
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=5)
                if grandchild is not None and compat.pid_alive(grandchild):
                    try:
                        os.kill(grandchild, 9)
                    except OSError:
                        pass


class DetachedTest(unittest.TestCase):
    def test_posix_uses_a_new_session(self):
        with mock.patch.object(compat, "is_windows", return_value=False):
            self.assertEqual(compat.detached_kwargs(), {"start_new_session": True})

    def test_windows_uses_the_literal_creation_flags(self):
        with mock.patch.object(compat, "is_windows", return_value=True):
            kwargs = compat.detached_kwargs()
        self.assertEqual(kwargs, {"creationflags": 0x00000200 | 0x08000000})
        self.assertEqual(kwargs["creationflags"], 0x08000200)


class FakeMsvcrt:
    def __init__(self):
        self.module = types.ModuleType("msvcrt")
        self.module.LK_NBLCK = 2
        self.module.LK_UNLCK = 0
        self.module.LK_LOCK = 1
        self.module.locking = mock.Mock()


class WindowsLockTest(unittest.TestCase):
    def test_lock_retries_until_it_gets_the_byte(self):
        fake = FakeMsvcrt()
        fake.module.locking.side_effect = [
            OSError(errno.EACCES, "held"),
            OSError(errno.EDEADLK, "held"),
            None,
        ]
        fh = mock.Mock()
        fh.fileno.return_value = 7
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.dict(sys.modules, {"msvcrt": fake.module}), \
                mock.patch.object(compat.os, "lseek") as lseek, \
                mock.patch.object(compat.time, "sleep") as sleep:
            compat.lock(fh)
        self.assertEqual(lseek.call_args_list, [
            mock.call(7, 1 << 30, os.SEEK_SET),
            mock.call(7, 1 << 30, os.SEEK_SET),
            mock.call(7, 1 << 30, os.SEEK_SET),
        ])
        self.assertEqual(fake.module.locking.call_args_list, [
            mock.call(7, 2, 1),
            mock.call(7, 2, 1),
            mock.call(7, 2, 1),
        ])
        self.assertEqual(sleep.call_count, 2)

    def test_lock_reraises_other_errors(self):
        fake = FakeMsvcrt()
        fake.module.locking.side_effect = OSError(errno.EINVAL, "bad")
        fh = mock.Mock()
        fh.fileno.return_value = 3
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.dict(sys.modules, {"msvcrt": fake.module}), \
                mock.patch.object(compat.os, "lseek"), \
                mock.patch.object(compat.time, "sleep") as sleep:
            with self.assertRaises(OSError) as caught:
                compat.lock(fh)
        self.assertEqual(caught.exception.errno, errno.EINVAL)
        self.assertEqual(fake.module.locking.call_count, 1)
        sleep.assert_not_called()

    def test_try_lock_raises_blocking_io_error_when_held(self):
        fake = FakeMsvcrt()
        fake.module.locking.side_effect = OSError(errno.EACCES, "held")
        fh = mock.Mock()
        fh.fileno.return_value = 4
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.dict(sys.modules, {"msvcrt": fake.module}), \
                mock.patch.object(compat.os, "lseek") as lseek:
            with self.assertRaises(BlockingIOError):
                compat.try_lock(fh)
        lseek.assert_called_once_with(4, 1 << 30, os.SEEK_SET)

    def test_try_lock_reraises_other_errors(self):
        fake = FakeMsvcrt()
        fake.module.locking.side_effect = OSError(errno.EINVAL, "bad")
        fh = mock.Mock()
        fh.fileno.return_value = 4
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.dict(sys.modules, {"msvcrt": fake.module}), \
                mock.patch.object(compat.os, "lseek"):
            with self.assertRaises(OSError) as caught:
                compat.try_lock(fh)
        self.assertNotIsInstance(caught.exception, BlockingIOError)

    def test_try_lock_succeeds_and_unlock_seeks_first(self):
        fake = FakeMsvcrt()
        fh = mock.Mock()
        fh.fileno.return_value = 5
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.dict(sys.modules, {"msvcrt": fake.module}), \
                mock.patch.object(compat.os, "lseek") as lseek:
            compat.try_lock(fh)
            compat.unlock(fh)
        self.assertEqual(lseek.call_args_list, [
            mock.call(5, 1 << 30, os.SEEK_SET),
            mock.call(5, 1 << 30, os.SEEK_SET),
        ])
        self.assertEqual(fake.module.locking.call_args_list, [
            mock.call(5, 2, 1),
            mock.call(5, 0, 1),
        ])

    def test_locked_unlocks_even_when_the_body_raises(self):
        with mock.patch.object(compat, "lock") as lock, \
                mock.patch.object(compat, "unlock") as unlock:
            with self.assertRaises(RuntimeError):
                with compat.locked("fh"):
                    raise RuntimeError("boom")
        lock.assert_called_once_with("fh")
        unlock.assert_called_once_with("fh")


class WindowsPidTest(unittest.TestCase):
    def setUp(self):
        self.open_process = mock.Mock()
        self.wait = mock.Mock()
        self.close = mock.Mock()
        self.kernel = (self.open_process, self.wait, self.close)
        patches = [
            mock.patch.object(compat, "is_windows", return_value=True),
            mock.patch.object(compat, "_win32_kernel32", return_value=self.kernel),
            mock.patch.object(compat, "_last_error", return_value=compat.ERROR_ACCESS_DENIED),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_wait_timeout_means_alive_and_closes_the_handle(self):
        self.open_process.return_value = 4321
        self.wait.return_value = compat.WAIT_TIMEOUT
        self.assertTrue(compat.pid_alive(99))
        self.open_process.assert_called_once_with(
            compat.PROCESS_SYNCHRONIZE | compat.PROCESS_QUERY_LIMITED_INFORMATION, 0, 99)
        self.wait.assert_called_once_with(4321, 0)
        self.close.assert_called_once_with(4321)

    def test_signalled_object_means_gone(self):
        self.open_process.return_value = 4321
        self.wait.return_value = 0
        self.assertFalse(compat.pid_alive(99))
        self.close.assert_called_once_with(4321)

    def test_null_handle_is_alive_only_on_access_denied(self):
        self.open_process.return_value = 0
        self.assertTrue(compat.pid_alive(99))
        self.close.assert_not_called()
        with mock.patch.object(compat, "_last_error", return_value=87):
            self.assertFalse(compat.pid_alive(99))

    def test_nonpositive_pid_is_never_alive(self):
        self.assertFalse(compat.pid_alive(0))
        self.assertFalse(compat.pid_alive(-5))
        self.open_process.assert_not_called()


class WindowsKillTreeTest(unittest.TestCase):
    def test_taskkill_argv_and_flags(self):
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat.subprocess, "run") as run:
            compat.kill_tree(1234, force=False)
            compat.kill_tree(1234, force=True)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.args[0], ["taskkill", "/PID", "1234", "/T", "/F"])
            self.assertTrue(call.kwargs.get("capture_output"))
            self.assertEqual(call.kwargs.get("timeout"), 15)

    def test_taskkill_failures_never_raise(self):
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat.subprocess, "run",
                                  side_effect=OSError("missing")):
            compat.kill_tree(1234)
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat.subprocess, "run",
                                  side_effect=subprocess.TimeoutExpired(["taskkill"], 15)):
            compat.kill_tree(1234)

    @unittest.skipUnless(hasattr(os, "killpg"), "needs os.killpg")
    def test_posix_signal_follows_force(self):
        with mock.patch.object(compat, "is_windows", return_value=False), \
                mock.patch.object(compat.os, "killpg") as killpg:
            compat.kill_tree(55, force=False)
            compat.kill_tree(55, force=True)
        self.assertEqual(killpg.call_args_list, [
            mock.call(55, compat.signal.SIGTERM),
            mock.call(55, compat.signal.SIGKILL),
        ])
        with mock.patch.object(compat, "is_windows", return_value=False), \
                mock.patch.object(compat.os, "killpg", side_effect=ProcessLookupError):
            compat.kill_tree(55)
        with mock.patch.object(compat, "is_windows", return_value=False), \
                mock.patch.object(compat.os, "killpg", side_effect=PermissionError):
            compat.kill_tree(55)


class ReplaceTest(unittest.TestCase):
    def test_posix_replaces_directly(self):
        with mock.patch.object(compat, "is_windows", return_value=False), \
                mock.patch.object(compat.os, "replace") as replace:
            compat.replace("src", "dst")
        replace.assert_called_once_with("src", "dst")

    def test_windows_retries_permission_error_then_succeeds(self):
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat.os, "replace", side_effect=[
                    PermissionError("busy"), PermissionError("busy"), None]) as replace, \
                mock.patch.object(compat.time, "sleep") as sleep, \
                mock.patch.object(compat.time, "monotonic", return_value=0.0):
            compat.replace("src", "dst")
        self.assertEqual(replace.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        for call in replace.call_args_list:
            self.assertEqual(call.args, ("src", "dst"))

    def test_windows_gives_up_after_two_seconds(self):
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat.os, "replace",
                                  side_effect=PermissionError("busy")) as replace, \
                mock.patch.object(compat.time, "sleep") as sleep, \
                mock.patch.object(compat.time, "monotonic",
                                  side_effect=[0.0, 0.1, 2.5]):
            with self.assertRaises(PermissionError):
                compat.replace("src", "dst")
        self.assertEqual(replace.call_count, 2)
        self.assertEqual(sleep.call_count, 1)

    def test_windows_reraises_other_errors_at_once(self):
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat.os, "replace",
                                  side_effect=OSError(errno.ENOENT, "gone")) as replace, \
                mock.patch.object(compat.time, "sleep") as sleep:
            with self.assertRaises(OSError):
                compat.replace("src", "dst")
        self.assertEqual(replace.call_count, 1)
        sleep.assert_not_called()


class WindowsProcTest(unittest.TestCase):
    def run_windows(self, stdout="", returncode=0, side_effect=None):
        done = mock.Mock(returncode=returncode, stdout=stdout)
        patches = [
            mock.patch.object(proc.compat, "is_windows", return_value=True),
            mock.patch.object(proc.subprocess, "run", return_value=done),
        ]
        if side_effect is not None:
            patches[1] = mock.patch.object(proc.subprocess, "run", side_effect=side_effect)
        return patches

    def test_process_table_parses_a_list_and_a_null_command_line(self):
        rows = [
            {"ProcessId": 10, "ParentProcessId": 1,
             "CommandLine": '"C:\\Program Files\\aa\\aaagent.exe" dispatch 001-x',
             "Name": "aaagent.exe"},
            {"ProcessId": 11, "ParentProcessId": 10, "CommandLine": None, "Name": "svc.exe"},
        ]
        for patch in self.run_windows(json.dumps(rows)):
            patch.start()
            self.addCleanup(patch.stop)
        procs, has_environ = proc.process_table()
        self.assertFalse(has_environ)
        self.assertEqual(len(procs), 2)
        self.assertEqual(procs[0].pid, 10)
        self.assertEqual(procs[0].ppid, 1)
        self.assertEqual(procs[0].state, "R")
        self.assertEqual(procs[0].environ, {})
        self.assertEqual(procs[0].argv,
                         ["C:\\Program Files\\aa\\aaagent.exe", "dispatch", "001-x"])
        self.assertEqual(procs[1].argv, ["svc.exe"])
        argv = proc.subprocess.run.call_args.args[0]
        self.assertEqual(argv[0], "powershell")
        self.assertIn("-NoProfile", argv)
        self.assertIn("-NonInteractive", argv)
        query = argv[-1]
        self.assertIn("[Console]::OutputEncoding", query)
        self.assertIn("Get-CimInstance Win32_Process", query)
        self.assertIn("Select-Object ProcessId,ParentProcessId,CommandLine,Name", query)
        self.assertIn("ConvertTo-Json -Compress", query)
        self.assertEqual(proc.subprocess.run.call_args.kwargs.get("timeout"), 15)
        self.assertEqual(proc.subprocess.run.call_args.kwargs.get("encoding"), "utf-8")
        self.assertEqual(proc.subprocess.run.call_args.kwargs.get("creationflags"),
                         compat.CREATE_NO_WINDOW)

    def test_process_table_accepts_a_single_object(self):
        row = {"ProcessId": 7, "ParentProcessId": 3,
               "CommandLine": "program.exe --x", "Name": "program.exe"}
        for patch in self.run_windows(json.dumps(row)):
            patch.start()
            self.addCleanup(patch.stop)
        procs, has_environ = proc.process_table()
        self.assertFalse(has_environ)
        self.assertEqual(len(procs), 1)
        self.assertEqual((procs[0].pid, procs[0].ppid), (7, 3))
        self.assertEqual(procs[0].argv, ["program.exe", "--x"])

    def test_process_table_failures_give_empty(self):
        cases = [
            {"stdout": "not json"},
            {"stdout": None, "returncode": 0},
            {"stdout": "", "returncode": 1},
            {"stdout": "", "side_effect": OSError("no powershell")},
            {"stdout": "", "side_effect": subprocess.TimeoutExpired(["powershell"], 15)},
        ]
        for case in cases:
            with mock.patch.object(proc.compat, "is_windows", return_value=True), \
                    mock.patch.object(proc.subprocess, "run",
                                      return_value=mock.Mock(returncode=case.get("returncode", 0),
                                                             stdout=case["stdout"])) \
                    as run:
                if "side_effect" in case:
                    run.side_effect = case["side_effect"]
                self.assertEqual(proc.process_table(), ([], False), case)

    def test_read_stat_and_cmdline_filter_by_pid(self):
        row = {"ProcessId": 123, "ParentProcessId": 4,
               "CommandLine": '"C:\\app\\x.exe" -q "a b"', "Name": "x.exe"}
        with mock.patch.object(proc.compat, "is_windows", return_value=True), \
                mock.patch.object(proc.subprocess, "run",
                                  return_value=mock.Mock(returncode=0,
                                                         stdout=json.dumps(row))) as run:
            self.assertEqual(proc.read_stat(123), (4, "R"))
            self.assertIn('-Filter "ProcessId=123"', run.call_args.args[0][-1])
            self.assertEqual(proc.read_cmdline(123),
                             ["C:\\app\\x.exe", "-q", "a b"])
            self.assertIn('-Filter "ProcessId=123"', run.call_args.args[0][-1])

    def test_read_stat_and_cmdline_missing_or_failed(self):
        with mock.patch.object(proc.compat, "is_windows", return_value=True), \
                mock.patch.object(proc.subprocess, "run",
                                  return_value=mock.Mock(returncode=0, stdout="")) as run:
            self.assertIsNone(proc.read_stat(123))
            self.assertEqual(proc.read_cmdline(123), [])
        with mock.patch.object(proc.compat, "is_windows", return_value=True), \
                mock.patch.object(proc.subprocess, "run",
                                  return_value=mock.Mock(returncode=1, stdout="")) as run:
            self.assertIsNone(proc.read_stat(123))
            self.assertEqual(proc.read_cmdline(123), [])

    def test_read_environ_is_empty_on_windows(self):
        with mock.patch.object(proc.compat, "is_windows", return_value=True), \
                mock.patch.object(proc.subprocess, "run") as run:
            self.assertEqual(proc.read_environ(123), {})
        run.assert_not_called()


class SplitWindowsCommandTest(unittest.TestCase):
    def test_unquoted_path_keeps_backslashes(self):
        self.assertEqual(proc.split_windows_command("C:\\path\\to\\app.exe"),
                         ["C:\\path\\to\\app.exe"])

    def test_quoted_paths_and_arguments(self):
        self.assertEqual(
            proc.split_windows_command('"C:\\Program Files\\App\\app.exe" --flag "a b"'),
            ["C:\\Program Files\\App\\app.exe", "--flag", "a b"])

    def test_backslash_escapes_only_a_quote(self):
        self.assertEqual(proc.split_windows_command("a\\\\b c"), ["a\\\\b", "c"])
        self.assertEqual(proc.split_windows_command('"a\\"b"'), ['a"b'])
        self.assertEqual(proc.split_windows_command('a\\"b'), ['a"b'])

    def test_empty_and_doubled_quotes(self):
        self.assertEqual(proc.split_windows_command(""), [])
        self.assertEqual(proc.split_windows_command('"" x'), ["", "x"])
        self.assertEqual(proc.split_windows_command('"a""b"'), ['a"b'])

    def test_unclosed_quote(self):
        self.assertEqual(proc.split_windows_command('"abc def'), ["abc def"])


class NoFcntlImportTest(unittest.TestCase):
    def test_the_four_modules_do_not_mention_fcntl(self):
        for rel in ("lib/aaagent/tasks.py", "lib/aaagent/gitutil.py",
                    "lib/aaagent/driver.py", "lib/aaagent/branching.py"):
            text = (ROOT / rel).read_text()
            self.assertNotIn("fcntl", text, rel)


if __name__ == "__main__":
    unittest.main()
