"""Windows runtime branches of aaagent, simulated on POSIX.

`compat.is_windows` is looked up at call time, so every Windows branch can be driven here
without a Windows machine. One test at the end exercises the real stop-file shutdown path
with a subprocess daemon and a real long-running job.
"""

import importlib.abc
import importlib.machinery
import importlib.util
import io
import json
import os
import tomllib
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

from aaagent import (backends, chat_idle, compat, config, killer, proc,  # noqa: E402
                     sandbox, tui, worker, worktrees)

LAUNCHER = ROOT / "bin" / "aaagent"
HOOK = ROOT / "claude" / "hooks" / "chat_stop.py"


def load_script(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def completed(returncode: int = 0, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout)


def fake_proc(pid: int, ppid: int, argv: list[str]) -> proc.Proc:
    return proc.Proc(pid, ppid, "R", argv, {})


def wait_until(predicate, timeout=10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class SimulatedWindowsImportTest(unittest.TestCase):
    def test_every_module_imports_with_posix_modules_blocked(self):
        script = (
            "import importlib, importlib.abc, pathlib, shutil, subprocess, sys, tempfile, types\n"
            "BLOCKED = {'fcntl', 'curses', 'termios', 'pwd', 'resource'}\n"
            "class Block(importlib.abc.MetaPathFinder):\n"
            "    def find_spec(self, fullname, path=None, target=None):\n"
            "        if fullname.split('.')[0] in BLOCKED:\n"
            "            raise ImportError('blocked: ' + fullname)\n"
            "        return None\n"
            "sys.meta_path.insert(0, Block())\n"
            "sys.platform = 'win32'\n"
            "msvcrt = types.ModuleType('msvcrt')\n"
            "msvcrt.LK_NBLCK, msvcrt.LK_UNLCK = 2, 0\n"
            "msvcrt.locking = lambda *args: None\n"
            "sys.modules['msvcrt'] = msvcrt\n"
            "shutil.which = lambda cmd, mode=None: None\n"
            "root = pathlib.Path(" + repr(str(ROOT)) + ")\n"
            "sys.path.insert(0, str(root / 'lib'))\n"
            "for path in sorted((root / 'lib' / 'aaagent').glob('*.py')):\n"
            "    importlib.import_module('aaagent.' + path.stem)\n"
            "spec = importlib.util.spec_from_file_location('chat_stop', root / 'claude' / 'hooks' / 'chat_stop.py')\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "from aaagent import tui\n"
            "assert tui.curses is None\n"
            "assert isinstance(tui.KEY_ENTER, tuple) and isinstance(tui.KEY_BACKSPACE, int)\n"
            "with tempfile.TemporaryDirectory() as tmp:\n"
            "    assert tui.snapshot(pathlib.Path(tmp))\n"
            "print('IMPORTS OK')\n"
        )
        done = subprocess.run([sys.executable, "-W", "ignore", "-c", script],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("IMPORTS OK", done.stdout)


class LauncherUtf8Test(unittest.TestCase):
    def setUp(self):
        self.launcher = load_script(LAUNCHER, "aaagent_launcher")

    def test_posix_does_nothing(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(self.launcher.subprocess, "call") as call:
            self.assertIsNone(self.launcher.ensure_utf8(win32=False, utf8_mode=0))
            self.assertNotIn("PYTHONUTF8", os.environ)
        call.assert_not_called()

    def test_windows_reruns_itself_with_utf8_when_not_in_utf8_mode(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(self.launcher.sys, "argv", ["aaagent", "status", "--json"]), \
                mock.patch.object(self.launcher.subprocess, "call", return_value=7) as call:
            with self.assertRaises(SystemExit) as caught:
                self.launcher.ensure_utf8(str(LAUNCHER), win32=True, utf8_mode=0)
            self.assertEqual(caught.exception.code, 7)
            self.assertEqual(os.environ["PYTHONUTF8"], "1")
        call.assert_called_once_with(
            [sys.executable, "-X", "utf8", str(LAUNCHER), "status", "--json"])

    def test_windows_already_in_utf8_mode_sets_env_for_children(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(self.launcher.subprocess, "call") as call:
            result = self.launcher.ensure_utf8(win32=True, utf8_mode=1)
            self.assertIsNone(result)
            self.assertEqual(os.environ["PYTHONUTF8"], "1")
        call.assert_not_called()


class ResolveArgvTest(unittest.TestCase):
    def test_posix_returns_argv_unchanged(self):
        with mock.patch.object(compat, "is_windows", return_value=False), \
                mock.patch.object(compat.shutil, "which") as which:
            self.assertEqual(compat.resolve_argv(["opencode", "run", "-m", "x"]),
                             ["opencode", "run", "-m", "x"])
        which.assert_not_called()

    def test_windows_non_shim_is_resolved_with_which(self):
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat.shutil, "which",
                                  side_effect=lambda name: "C:\\bin\\opencode.exe"
                                  if name == "opencode" else None):
            self.assertEqual(compat.resolve_argv(["opencode", "run"]),
                             ["C:\\bin\\opencode.exe", "run"])

    def test_npm_cmd_shim_uses_node_next_to_the_shim(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim = Path(tmp) / "opencode.cmd"
            shim.write_text(
                '@echo off\n'
                'set "NODE_EXE=%~dp0\\node.exe"\n'
                '"%NODE_EXE%" "%~dp0\\node_modules\\@opencode\\cli\\bin\\opencode.js" %*\n')
            (Path(tmp) / "node.exe").write_text("")
            with mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(compat.shutil, "which",
                                      side_effect=lambda name: str(shim)
                                      if name == "opencode" else "C:\\else\\node.exe"):
                argv = compat.resolve_argv(["opencode", "session", "export", "ses_1"])
            self.assertEqual(argv, [
                str(Path(tmp) / "node.exe"),
                str(Path(tmp) / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.js"),
                "session", "export", "ses_1"])

    def test_npm_cmd_shim_falls_back_to_node_on_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim = Path(tmp) / "opencode.cmd"
            shim.write_text(
                '@echo off\n'
                '"%dp0%\\node.exe" "%dp0%\\node_modules\\opencode\\bin\\opencode.js" %*\n')
            with mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(compat.shutil, "which",
                                      side_effect=lambda name: str(shim)
                                      if name == "opencode" else "C:\\node\\node.exe"):
                argv = compat.resolve_argv(["opencode", "run"])
            self.assertEqual(argv, [
                "C:\\node\\node.exe",
                str(Path(tmp) / "node_modules" / "opencode" / "bin" / "opencode.js"), "run"])

    def test_exe_target_in_shim_is_used_directly(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim = Path(tmp) / "tool.cmd"
            shim.write_text('@echo off\n"%~dp0\\bin\\real.exe" %*\n')
            with mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(compat.shutil, "which", return_value=str(shim)):
                argv = compat.resolve_argv(["tool", "--flag"])
            self.assertEqual(argv, [str(Path(tmp) / "bin" / "real.exe"), "--flag"])

    def test_unparseable_or_missing_shim_keeps_the_resolved_cmd(self):
        with tempfile.TemporaryDirectory() as tmp:
            shim = Path(tmp) / "tool.cmd"
            shim.write_text('@echo off\ncall something-else\n')
            with mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(compat.shutil, "which", return_value=str(shim)):
                self.assertEqual(compat.resolve_argv(["tool", "x"]), [str(shim), "x"])
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat.shutil, "which", return_value=None):
            self.assertEqual(compat.resolve_argv(["missing", "x"]), ["missing", "x"])


class UnderTest(unittest.TestCase):
    def test_posix_is_case_sensitive_and_uses_slashes(self):
        with mock.patch.object(compat, "is_windows", return_value=False):
            self.assertEqual(compat.under("/proj/src/a.py", "/proj"), "src/a.py")
            self.assertEqual(compat.under("/proj", "/proj"), "")
            self.assertIsNone(compat.under("/proj2/a.py", "/proj"))
            self.assertIsNone(compat.under("C:\\proj\\a.py", "C:\\proj"))

    def test_windows_accepts_both_separators_and_ignores_case(self):
        with mock.patch.object(compat, "is_windows", return_value=True):
            self.assertEqual(compat.under("C:\\Proj\\src\\a.py", "c:/proj"), "src\\a.py")
            self.assertEqual(compat.under("C:/Proj/src/a.py", "C:\\Proj\\"), "src/a.py")
            self.assertEqual(compat.under("c:\\proj", "C:/Proj"), "")
            self.assertIsNone(compat.under("C:\\Proj2\\a.py", "C:\\Proj"))
            self.assertIsNone(compat.under("D:\\Proj\\a.py", "C:\\Proj"))


class WorkerWindowsTest(unittest.TestCase):
    def test_pid_alive_alias_and_write_json_use_compat(self):
        with mock.patch.object(compat, "pid_alive", return_value=True) as alive:
            self.assertTrue(worker.pid_alive(4321))
        alive.assert_called_once_with(4321)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.json"
            with mock.patch.object(worker.compat, "replace", wraps=compat.replace) as replace:
                worker.write_json(path, {"a": 1})
            replace.assert_called_once()
            self.assertEqual(json.loads(path.read_text()), {"a": 1})

    def test_start_background_uses_compat_lock_and_detached_kwargs(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            flags = compat.CREATE_NEW_PROCESS_GROUP | compat.CREATE_NO_WINDOW
            fake = mock.Mock(pid=5678)
            with mock.patch.object(worker.compat, "detached_kwargs",
                                   return_value={"creationflags": flags}), \
                    mock.patch.object(worker.subprocess, "Popen", return_value=fake) as popen, \
                    mock.patch.object(worker, "worker_pid", side_effect=[None, 5678]):
                self.assertEqual(worker.start_background(project, "worker1"), 5678)
            self.assertEqual(popen.call_args.kwargs["creationflags"], flags)
            self.assertNotIn("start_new_session", popen.call_args.kwargs)
            lock = worker.workers_dir(project) / "worker1.lock"
            with lock.open("a+") as fh:
                compat.try_lock(fh)  # the compat.locked context released its lock
                compat.unlock(fh)

    def test_run_job_resolves_argv_and_uses_detached_kwargs(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            project.mkdir()
            cfg = config.Config.load(project)
            job = {"id": "job-1", "task": "001-x", "phase": "implement", "round": 1,
                   "worker": "worker1", "model": "opencode-go/fake", "agent": "worker",
                   "prompt": "hi", "log": str(Path(tmp) / "job.log")}
            fake = mock.Mock(pid=88, stdout=io.StringIO())
            fake.wait.return_value = 0
            flags = 0x08000200
            expected = ["C:\\node\\node.exe", "C:\\npm\\opencode.js", "run"]
            with mock.patch.object(worker.compat, "resolve_argv",
                                   return_value=expected) as resolve, \
                    mock.patch.object(worker.compat, "detached_kwargs",
                                      return_value={"creationflags": flags}), \
                    mock.patch.object(worker.subprocess, "Popen", return_value=fake) as popen, \
                    redirect_stdout(io.StringIO()):
                result = worker.run_job(project, job, cfg)
            self.assertEqual(result["status"], "ok")
            self.assertEqual(resolve.call_args.args[0][0], cfg.opencode_bin)
            self.assertEqual(popen.call_args.args[0], expected)
            self.assertEqual(popen.call_args.kwargs["creationflags"], flags)
            self.assertNotIn("start_new_session", popen.call_args.kwargs)

    def test_claude_job_disables_the_powershell_tool_only_on_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            project.mkdir()
            cfg = config.Config.load(project)
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_USE_POWERSHELL_TOOL": "1"}):
                for backend, model, win32, expected in (
                        ("claude", "claude-sonnet-4", True, "0"),
                        ("claude", "claude-sonnet-4", False, "1"),
                        ("opencode", "opencode-go/glm", True, "1")):
                    with self.subTest(backend=backend, windows=win32):
                        job = {"id": "job-ps", "task": "001-x", "phase": "implement",
                               "round": 1, "worker": "worker1", "model": model,
                               "backend": backend, "agent": "worker", "prompt": "hi",
                               "log": str(Path(tmp) / "job.log")}
                        fake = mock.Mock(pid=88, stdout=io.StringIO())
                        fake.wait.return_value = 0
                        with mock.patch.object(compat, "is_windows", return_value=win32), \
                                mock.patch.object(backends, "worker_claude",
                                                  return_value="claude"), \
                                mock.patch.object(worker.subprocess, "Popen",
                                                  return_value=fake) as popen, \
                                redirect_stdout(io.StringIO()):
                            worker.run_job(project, job, cfg)
                        self.assertEqual(
                            popen.call_args.kwargs["env"]["CLAUDE_CODE_USE_POWERSHELL_TOOL"],
                            expected)

    def test_stop_writes_stop_file_with_target_pid_on_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            worker.workers_dir(project).mkdir(parents=True)
            with mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(worker, "worker_pid", return_value=1234), \
                    mock.patch.object(worker.os, "kill") as kill:
                self.assertTrue(worker.stop(project, "worker1"))
            kill.assert_not_called()
            self.assertEqual(worker.stop_file(project, "worker1").read_text(), "1234\n")

    def test_stop_posix_still_sends_sigterm(self):
        with mock.patch.object(compat, "is_windows", return_value=False), \
                mock.patch.object(worker, "worker_pid", return_value=1234), \
                mock.patch.object(worker.os, "kill") as kill:
            self.assertTrue(worker.stop(Path("/tmp/proj"), "worker1"))
        kill.assert_called_once_with(1234, signal.SIGTERM)

    def test_kill_all_uses_compat_kill_tree(self):
        with mock.patch.object(worker, "_procs", {"j": mock.Mock(pid=91)}), \
                mock.patch.object(worker.compat, "kill_tree") as kill_tree:
            worker._kill_all()
        kill_tree.assert_called_once_with(91)

    def test_timeout_kill_uses_kill_tree_once_on_windows_and_twice_on_posix(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            project.mkdir()
            cfg = config.Config.load(project)
            job = {"id": "job-2", "task": "001-x", "phase": "implement", "round": 1,
                   "worker": "worker1", "model": "opencode-go/fake", "agent": "worker",
                   "prompt": "hi", "log": str(Path(tmp) / "job.log")}
            for win32 in (True, False):
                with self.subTest(windows=win32):
                    fake = mock.Mock(pid=99, stdout=io.StringIO())
                    fake.wait.return_value = 0
                    captured = []

                    def make_timer(delay, fn, *args, **kwargs):
                        captured.append(fn)
                        return mock.Mock()

                    def is_windows():
                        # Only the timeout `kill()` closure takes the Windows branch.
                        return win32 and sys._getframe(1).f_code.co_name == "kill"

                    with mock.patch.object(compat, "is_windows", is_windows), \
                            mock.patch.object(worker.compat, "kill_tree") as kill_tree, \
                            mock.patch.object(worker.time, "sleep") as sleep, \
                            mock.patch.object(worker.threading, "Timer",
                                              side_effect=make_timer), \
                            mock.patch.object(worker.subprocess, "Popen", return_value=fake), \
                            redirect_stdout(io.StringIO()):
                        worker.run_job(project, job, cfg)
                        self.assertEqual(len(captured), 1)
                        captured[-1]()
                    if win32:
                        kill_tree.assert_called_once_with(99)
                        sleep.assert_not_called()
                    else:
                        self.assertEqual(kill_tree.call_args_list, [
                            mock.call(99), mock.call(99, force=True)])
                        sleep.assert_called_once_with(5)

    def test_restart_on_windows_spawns_replacement_instead_of_execv(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            pid = worker.pid_file(project, "worker1")
            pid.parent.mkdir(parents=True)
            pid.write_text(f"{os.getpid()}\n")
            argv = ["bin/aaagent", "worker", "worker1"]
            out = io.StringIO()
            with mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(worker, "code_fingerprint", return_value=200.0), \
                    mock.patch.object(worker.subprocess, "run", return_value=completed(0)), \
                    mock.patch.object(worker.subprocess, "Popen") as popen, \
                    mock.patch.object(worker.os, "execv") as execv, \
                    mock.patch.object(worker.sys, "argv", argv), \
                    redirect_stdout(out):
                with self.assertRaises(SystemExit) as caught:
                    worker._restart_if_code_changed(100.0, "[w]", [0.0], project)
            self.assertEqual(caught.exception.code, 0)
            execv.assert_not_called()
            self.assertFalse(pid.exists())
            self.assertEqual(popen.call_args.args[0], [sys.executable, *argv])
            kwargs = popen.call_args.kwargs
            self.assertEqual(kwargs["creationflags"], 0x08000200)
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertIs(kwargs["stdout"], out)
            self.assertEqual(kwargs["stderr"], subprocess.STDOUT)

    def test_restart_on_windows_restores_pid_file_when_popen_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            pid = worker.pid_file(project, "worker1")
            pid.parent.mkdir(parents=True)
            pid.write_text(f"{os.getpid()}\n")
            with mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(worker, "code_fingerprint", return_value=200.0), \
                    mock.patch.object(worker.subprocess, "run", return_value=completed(0)), \
                    mock.patch.object(worker.subprocess, "Popen",
                                      side_effect=OSError("spawn failed")), \
                    mock.patch.object(worker.os, "execv") as execv, \
                    redirect_stdout(io.StringIO()):
                worker._restart_if_code_changed(100.0, "[w]", [0.0], project)
            execv.assert_not_called()
            self.assertEqual(pid.read_text(), f"{os.getpid()}\n")

    def test_watch_stop_file_interrupts_before_killing_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            path = worker.stop_file(project, "worker1")
            path.parent.mkdir(parents=True)
            path.write_text(f"{os.getpid()}\n")
            calls = []
            with mock.patch.object(worker.time, "sleep", side_effect=[None, RuntimeError("done")]), \
                    mock.patch.object(worker._thread, "interrupt_main",
                                      side_effect=lambda: calls.append("interrupt")), \
                    mock.patch.object(worker, "_kill_all",
                                      side_effect=lambda: calls.append("kill")):
                with self.assertRaises(RuntimeError):
                    worker._watch_stop_file(project, "worker1")
            self.assertEqual(calls, ["interrupt", "kill"])
            self.assertFalse(path.exists())

    def test_serve_windows_sets_sigint_drops_stale_stop_file_and_starts_watcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            project.mkdir()
            stale = worker.stop_file(project, "worker1")
            stale.parent.mkdir(parents=True)
            stale.write_text("999999\n")

            def is_windows():
                return sys._getframe(1).f_code.co_name == "serve"

            with mock.patch.object(compat, "is_windows", is_windows), \
                    mock.patch.object(worker, "pid_alive", return_value=False), \
                    mock.patch.object(worker.signal, "signal") as signal_fn, \
                    mock.patch.object(worker.threading, "Thread") as thread_cls, \
                    mock.patch.dict(os.environ, {"AAAGENT_USER_CONFIG": str(Path(tmp) / "no.toml")}), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(worker.serve(project, "worker1", once=True, quiet_wait=True), 0)
            signal_fn.assert_called_once_with(signal.SIGINT, signal.default_int_handler)
            self.assertFalse(stale.exists())
            thread_cls.assert_called_once()
            self.assertEqual(thread_cls.call_args.kwargs["target"], worker._watch_stop_file)
            self.assertTrue(thread_cls.call_args.kwargs["daemon"])
            self.assertFalse(worker.pid_file(project, "worker1").exists())

    @unittest.skipIf(sys.platform == "win32",
                     "uses a POSIX shebang script and POSIX process groups")
    def test_real_stop_file_ends_a_daemon_and_its_long_job(self):
        """One real end-to-end stop on this machine, with only the stop mechanism patched."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            project = tmp / "proj"
            project.mkdir()
            job_pid_file = tmp / "job.pid"
            fake = tmp / "fake_opencode"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import os, time\n"
                f"open({str(job_pid_file)!r}, 'w').write(str(os.getpid()))\n"
                "time.sleep(60)\n")
            fake.chmod(0o755)
            job = {"task": "001-stop", "phase": "implement", "round": 1,
                   "worker": "worker1", "model": "opencode-go/fake", "agent": "worker",
                   "prompt": "hi", "log": str(tmp / "job.log")}
            job = worker.enqueue(project, job)
            env = dict(os.environ)
            env.update({
                "AAAGENT_OPENCODE_BIN": str(fake),
                "AAAGENT_USER_CONFIG": str(tmp / "no.toml"),
                "AAAGENT_POLL_SECONDS": "0.05",
                "NO_COLOR": "1",
            })
            script = (
                "import pathlib, sys\n"
                f"sys.path.insert(0, {str(ROOT / 'lib')!r})\n"
                "from aaagent import compat, worker\n"
                "def patched_is_windows():\n"
                "    return sys._getframe(1).f_code.co_name in ('serve', '_watch_stop_file')\n"
                "compat.is_windows = patched_is_windows\n"
                f"sys.exit(worker.serve(pathlib.Path({str(project)!r}), 'worker1', quiet_wait=True))\n"
            )
            daemon = subprocess.Popen([sys.executable, "-u", "-c", script], env=env,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True)
            job_pid = None
            try:
                if not wait_until(lambda: job_pid_file.is_file()):
                    daemon.kill()
                    out, err = daemon.communicate(timeout=5)
                    self.fail(f"the fake long job never started; stdout={out!r}; stderr={err!r}")
                job_pid = int(job_pid_file.read_text().strip())
                self.assertTrue(compat.pid_alive(job_pid))
                result_path = worker.result_path(project, job["id"])
                self.assertFalse(result_path.exists())

                def stop_is_windows():
                    return sys._getframe(1).f_code.co_name == "stop"

                with mock.patch.object(compat, "is_windows", stop_is_windows):
                    self.assertTrue(worker.stop(project, "worker1"))
                if not wait_until(lambda: result_path.is_file(), timeout=10):
                    daemon.kill()
                    out, err = daemon.communicate(timeout=5)
                    self.fail(f"the daemon did not write a stopped result; "
                              f"stdout={out!r}; stderr={err!r}; "
                              f"stop_exists={worker.stop_file(project, 'worker1').exists()}")
                result = json.loads(result_path.read_text())
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["error"], "worker was stopped during the job")
                self.assertFalse(compat.pid_alive(job_pid), "the long job survived the stop")
                daemon.wait(timeout=10)
                self.assertEqual(daemon.returncode, 0)
            finally:
                if daemon.poll() is None:
                    daemon.kill()
                    daemon.wait(timeout=5)
                if job_pid is not None and compat.pid_alive(job_pid):
                    try:
                        compat.kill_tree(job_pid, force=True)
                    except OSError:
                        pass
            self.assertFalse(worker.pid_file(project, "worker1").exists())


class KillerWindowsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"

    def test_ancestors_uses_the_process_table(self):
        procs = [fake_proc(10, 1, ["init"]), fake_proc(20, 10, ["a"]),
                 fake_proc(30, 20, ["b"])]
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(killer, "_process_table", return_value=(procs, False)), \
                mock.patch.object(killer, "_read_stat") as read_stat:
            self.assertEqual(killer._ancestors(30, {}), {30, 20, 10})
        read_stat.assert_not_called()

    def test_role_treats_agy_as_chat(self):
        with mock.patch.object(compat, "is_windows", return_value=True):
            self.assertEqual(killer._role(["C:\\bin\\agy.exe", "-p", "hi"]), "chat")
        with mock.patch.object(compat, "is_windows", return_value=False):
            self.assertEqual(killer._role(["/usr/bin/agy", "-p", "hi"]), "chat")

    def test_inside_project_uses_compat_under(self):
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(killer.os.path, "realpath", side_effect=lambda p: p):
            self.assertTrue(killer._inside_project("c:\\proj", "C:/Proj"))
            self.assertTrue(killer._inside_project(
                "C:\\proj\\.aaagent\\worktrees\\001-a", "C:\\Proj"))
            self.assertFalse(killer._inside_project("c:\\proj\\sub\\dir", "C:/Proj"))
            self.assertFalse(killer._inside_project("C:\\proj2\\file.txt", "C:\\Proj"))

    def test_inside_project_excludes_subfolders_outside_worktrees_on_posix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.realpath(Path(tmp) / "root")
            Path(root).mkdir()
            self.assertTrue(killer._inside_project(root, root))
            self.assertTrue(killer._inside_project(
                str(Path(root) / ".aaagent" / "worktrees" / "001-a"), root))
            self.assertFalse(killer._inside_project(str(Path(root) / "inner"), root))
            self.assertFalse(killer._inside_project(str(Path(root) / ".aaagent" / "queue"), root))
            self.assertFalse(killer._inside_project(root + "2", root))

    def test_gone_uses_compat_pid_alive(self):
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat, "pid_alive", return_value=False) as alive, \
                mock.patch.object(killer, "_read_stat") as read_stat:
            self.assertTrue(killer._gone(77))
        alive.assert_called_once_with(77)
        read_stat.assert_not_called()

    def test_find_targets_uses_worker_pids_drivers_and_chat_pid(self):
        (self.project / ".aaagent" / "workers").mkdir(parents=True)
        (self.project / ".aaagent" / "workers" / "worker1.pid").write_text("10\n")
        for task, text in (("001-a", "{}"), ("002-b", '{"exit_code": 0}')):
            folder = self.project / ".aaagent" / "tasks" / task
            folder.mkdir(parents=True)
            (folder / "driver.json").write_text(text)
        (self.project / ".aaagent" / "chat.pid").write_text("40\n")
        procs = [
            fake_proc(10, 1, ["python", "aaagent", "worker", "worker1"]),
            fake_proc(11, 10, ["claude", "-p"]),
            fake_proc(20, 1, ["python", "aaagent", "dispatch", "001-a"]),
            fake_proc(21, 20, ["node", "child.exe"]),
            fake_proc(30, 1, ["python", "aaagent", "dispatch", "002-b"]),
            fake_proc(40, 1, ["python", "aaagent", "chat"]),
            fake_proc(50, 1, ["python", "other.exe"]),
        ]
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(killer, "_process_table", return_value=(procs, False)), \
                mock.patch.object(killer.worker, "pid_alive", return_value=True):
            targets, _ = killer.find_targets(self.project)
        by_pid = {t.pid: t for t in targets}
        self.assertEqual(set(by_pid), {10, 11, 20, 21, 40})
        self.assertEqual(by_pid[10].role, "worker1")
        self.assertEqual(by_pid[11].role, "worker1 job")
        self.assertEqual(by_pid[20].role, "aaagent dispatch")
        self.assertEqual(by_pid[40].role, "aaagent chat")

    def test_kill_project_windows_kills_drivers_then_daemons_then_the_rest(self):
        (self.project / ".aaagent" / "workers").mkdir(parents=True)
        (self.project / ".aaagent" / "workers" / "worker1.pid").write_text("10\n")
        targets = [
            killer.Target(10, "worker1", "aaagent worker worker1"),
            killer.Target(11, "worker1 job", "claude -p"),
            killer.Target(20, "aaagent dispatch",
                          "python aaagent dispatch 001-a --foreground"),
            killer.Target(30, "aaagent chat", "python aaagent chat"),
        ]
        procs = [fake_proc(10, 1, ["python", "aaagent", "worker", "worker1"]),
                 fake_proc(11, 10, ["claude", "-p"]),
                 fake_proc(20, 1, ["python", "aaagent", "dispatch", "001-a", "--foreground"]),
                 fake_proc(30, 1, ["python", "aaagent", "chat"])]
        events = []
        dead = {10, 11, 20}

        def wait_gone(pids, timeout):
            events.append(("wait", set(pids), timeout))
            if timeout < 2.0:
                dead.update(pids)
            return [pid for pid in pids if pid not in dead]

        def find_targets(project, exclude):
            events.append(("find",))
            return targets, []

        def stop(project, name):
            events.append(("stop", project, name))
            return True

        def signal_process(pid, sig):
            events.append(("signal", pid, sig))
            return True

        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(killer, "find_targets", side_effect=find_targets), \
                mock.patch.object(killer, "_process_table", return_value=(procs, False)), \
                mock.patch.object(killer, "_chat_window", return_value=None), \
                mock.patch.object(killer, "_ancestors", return_value={1, 2}), \
                mock.patch.object(killer.worker, "stop", side_effect=stop), \
                mock.patch.object(killer, "_wait_gone", side_effect=wait_gone), \
                mock.patch.object(killer, "_gone", side_effect=lambda pid: pid in dead), \
                mock.patch.object(killer, "_signal", side_effect=signal_process):
            result = killer.kill_project(self.project, grace=2.0)
        self.assertEqual(events, [
            ("find",),
            ("signal", 20, signal.SIGTERM),
            ("stop", self.project, "worker1"),
            ("wait", {10, 11}, 2.0),
            ("find",),
            ("signal", 30, signal.SIGTERM),
            ("wait", {30}, 1.0),
        ])
        self.assertNotIn(getattr(signal, "SIGKILL", 9),
                         [e[2] for e in events if e[0] == "signal"])
        self.assertEqual({t.pid for t in result.killed}, {10, 20, 30})
        self.assertEqual(result.survivors, [])


class TuiWindowsTest(unittest.TestCase):
    def test_run_without_curses_prints_install_hint_and_returns_one(self):
        err = io.StringIO()
        with mock.patch.object(tui, "curses", None), redirect_stderr(err):
            self.assertEqual(tui.run(Path("/tmp/proj")), 1)
        text = err.getvalue()
        self.assertIn("windows-curses", text)
        self.assertIn("aaagent status", text)
        self.assertIn("aaagent logs -f", text)

    def test_snapshot_and_handle_key_work_without_curses(self):
        with mock.patch.object(tui, "curses", None), tempfile.TemporaryDirectory() as tmp:
            self.assertIsInstance(tui.snapshot(Path(tmp)), str)
            ui = tui.UI(picker=tui.Picker("pick", [("one", "1", ""), ("two", "2", "")],
                                          action=("choose",)))
            self.assertIsNone(tui.handle_key(ui, tui.KEY_DOWN, []))
            self.assertEqual(ui.picker.index, 1)
            self.assertEqual(tui.handle_key(ui, tui.KEY_ENTER[0], []), ("choose", "2"))
            self.assertEqual(tui.handle_key(ui, tui.KEY_RESIZE, []), None)


class ChatIdleWindowsTest(unittest.TestCase):
    def test_chat_running_uses_process_table(self):
        session = "ses_aaagent_123"
        me = os.getpid()
        procs = [fake_proc(me, 1, ["python", "-m", "aaagent.chat_idle", session]),
                 fake_proc(11, 1, ["C:\\npm\\opencode.js", "-s", session]),
                 fake_proc(12, 1, ["opencode", "session", "export", session]),
                 fake_proc(13, 1, ["cmd.exe", "/c", "echo", "-s", session])]
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(chat_idle.proc, "process_table",
                                  return_value=(procs, False)), \
                mock.patch.object(chat_idle.subprocess, "run") as run:
            self.assertTrue(chat_idle.chat_running(session, "opencode"))
        run.assert_not_called()

        procs_no_chat = [procs[0], procs[2], procs[3]]
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(chat_idle.proc, "process_table",
                                  return_value=(procs_no_chat, False)):
            self.assertFalse(chat_idle.chat_running(session, "opencode"))
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(chat_idle.proc, "process_table", return_value=([], False)):
            self.assertIsNone(chat_idle.chat_running(session, "opencode"))
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(chat_idle.proc, "process_table",
                                  side_effect=OSError("powershell failed")):
            self.assertIsNone(chat_idle.chat_running(session, "opencode"))

    def test_wait_until_idle_resolves_the_opencode_command(self):
        exported = json.dumps({"messages": [{"type": "idle", "time": {"created": 2000}}]})
        resolved = ["C:\\node\\node.exe", "C:\\npm\\opencode.js"]
        run = mock.Mock(return_value=completed(0, exported))
        with mock.patch.object(chat_idle.compat, "resolve_argv",
                               return_value=resolved) as resolve:
            self.assertTrue(chat_idle.wait_until_idle(Path("/tmp/proj"), "ses_1", 1000,
                                                      "C:\\npm\\opencode.cmd",
                                                      run=run, sleep=lambda _: None))
        resolve.assert_called_once_with(
            ["C:\\npm\\opencode.cmd", "session", "export", "ses_1", "--standalone"])
        self.assertEqual(run.call_args.args[0], resolved)

    def test_start_watcher_uses_detached_kwargs(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            (project / ".aaagent").mkdir(parents=True)
            (project / ".aaagent" / "chat.json").write_text(
                json.dumps({"backend": "opencode", "session_id": "ses_1"}))
            flags = 0x08000200
            with mock.patch.object(chat_idle.compat, "detached_kwargs",
                                   return_value={"creationflags": flags}), \
                    mock.patch.object(chat_idle.subprocess, "Popen") as popen:
                self.assertTrue(chat_idle.start_watcher(project))
            self.assertEqual(popen.call_args.kwargs["creationflags"], flags)
            self.assertNotIn("start_new_session", popen.call_args.kwargs)


class BackendsWindowsTest(unittest.TestCase):
    def test_find_claude_and_agy_look_for_exe_in_home_bin(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bin_dir = home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / "claude.exe").write_text("")
            (bin_dir / "agy.exe").write_text("")
            cfg = config.Config.load(home)
            with mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(backends.shutil, "which", return_value=None), \
                    mock.patch.object(backends.Path, "home", return_value=home), \
                    mock.patch.object(backends, "is_macos", return_value=False):
                self.assertEqual(backends.find_claude(cfg), str(bin_dir / "claude.exe"))
                self.assertEqual(backends.find_agy(cfg), str(bin_dir / "agy.exe"))

    def test_find_agy_checks_the_google_windows_install_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            appdata = Path(tmp) / "AppData" / "Local"
            agy = appdata / "agy" / "bin" / "agy.exe"
            agy.parent.mkdir(parents=True)
            agy.write_text("")
            cfg = config.Config.load(home)
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(appdata)}, clear=True), \
                    mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(backends.shutil, "which", return_value=None), \
                    mock.patch.object(backends.Path, "home", return_value=home), \
                    mock.patch.object(backends, "is_macos", return_value=False):
                self.assertEqual(backends.find_agy(cfg), str(agy))

    def test_find_agy_returns_none_without_localappdata(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cfg = config.Config.load(home)
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(backends.shutil, "which", return_value=None), \
                    mock.patch.object(backends.Path, "home", return_value=home), \
                    mock.patch.object(backends, "is_macos", return_value=False):
                self.assertIsNone(backends.find_agy(cfg))

    def test_find_claude_looks_for_bundled_claude_exe(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            bundled = (home / ".vscode-server" / "extensions" /
                       "anthropic.claude-code-1.2.3" / "resources" / "native-binary")
            bundled.mkdir(parents=True)
            (bundled / "claude.exe").write_text("")
            cfg = config.Config.load(home)
            with mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(backends.shutil, "which", return_value=None), \
                    mock.patch.object(backends.Path, "home", return_value=home), \
                    mock.patch.object(backends, "is_macos", return_value=False):
                self.assertEqual(backends.find_claude(cfg), str(bundled / "claude.exe"))

    def test_hook_uses_posix_quoting_with_forward_slashes(self):
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(backends.sys, "executable",
                                  "C:\\Program Files\\Python312\\python.exe"), \
                mock.patch.object(backends, "HOOKS", Path("C:\\aa\\claude\\hooks")):
            hook = backends._hook("guard_worker.py")
        self.assertEqual(hook,
                         "'C:/Program Files/Python312/python.exe' C:/aa/claude/hooks/guard_worker.py")
        self.assertNotIn("\\", hook)

    def test_all_three_describers_strip_windows_project_paths(self):
        project = Path("C:/Proj")
        win_path = "C:\\Proj\\src\\app.py"
        with mock.patch.object(compat, "is_windows", return_value=True):
            opencode = backends._describe_opencode(
                {"type": "tool_use", "part": {"tool": "edit",
                 "state": {"input": {"command": win_path}}}}, project)
            claude = backends._describe_claude(
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": win_path}}]}},
                project)
            agy = backends._describe_antigravity(
                {"event": "step_update", "step_update": {
                    "state": "DONE", "step_type": "tool", "tool_name": "edit",
                    "tool_info": {"parameters": {"Path": win_path}}}}, project)
        for line in (opencode, claude, agy):
            self.assertIn("src\\app.py", line)
            self.assertNotIn("C:\\Proj\\src", line)


class ConfigWindowsTest(unittest.TestCase):
    def test_opencode_bin_treats_a_backslash_as_a_path(self):
        cfg = config.Config.load(Path("/tmp"))
        with mock.patch.object(config, "is_macos", return_value=True), \
                mock.patch.object(config.shutil, "which", return_value=None), \
                mock.patch.dict(os.environ,
                                {"AAAGENT_OPENCODE_BIN": "C:\\npm\\opencode.cmd"}):
            self.assertEqual(cfg.opencode_bin, "C:\\npm\\opencode.cmd")

    def test_config_writes_use_compat_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text("[workers]\nmodel = 'x'\n\n[workers.worker3]\nmodel = 'y'\n")
            with mock.patch.object(compat, "is_windows", return_value=True), \
                    mock.patch.object(config.compat, "replace",
                                      wraps=compat.replace) as replace:
                config.set_toml_value(path, "workers", "model", "z")
                config.rename_toml_section(path, "workers.worker3", "workers.worker4")
                config.remove_toml_section(path, "workers.worker4")
            self.assertEqual(replace.call_count, 3)
            self.assertEqual(tomllib.loads(path.read_text())["workers"]["model"], "z")


class SandboxWindowsTest(unittest.TestCase):
    def test_windows_install_hints(self):
        with mock.patch.object(compat, "is_windows", return_value=True):
            bwrap_hint = sandbox.bwrap_install_hint()
            for hint in (bwrap_hint, sandbox.socat_install_hint()):
                self.assertIn("no OS sandbox", hint)
                self.assertIn("aaagent sandbox off", hint)
                self.assertIn("WSL2", hint)
                self.assertNotIn("Claude Code uses its own sandbox", hint)
            self.assertIn("aaagent ui", sandbox.tmux_install_hint())
            with self.assertRaises(FileNotFoundError) as caught:
                sandbox.bwrap_argv(["claude"], project=Path("C:/Proj"),
                                   workdir=Path("C:/Proj"), task_id="001-a",
                                   phase="implement", cfg=None)
            self.assertIn(bwrap_hint, str(caught.exception))


class WorktreesWindowsTest(unittest.TestCase):
    def test_symlink_failure_warns_on_windows_and_reraises_on_posix(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "proj"
            (project / "shared").mkdir(parents=True)
            path = project / ".aaagent" / "worktrees" / "001-a"
            path.mkdir(parents=True)
            with mock.patch.object(worktrees, "settings",
                                   return_value={"links": ["shared"], "setup": ""}), \
                    mock.patch.object(worktrees, "path_for", return_value=path), \
                    mock.patch.object(worktrees, "_git"), \
                    mock.patch.object(Path, "symlink_to",
                                      side_effect=OSError("privilege not held")):
                task = mock.Mock(id="001-a")
                with mock.patch.object(compat, "is_windows", return_value=True), \
                        redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(worktrees.create(project, None, task, "main"), path)
                self.assertIn("Developer Mode", out.getvalue())
                self.assertFalse((path / "shared").exists())
                with mock.patch.object(compat, "is_windows", return_value=False):
                    with self.assertRaises(OSError):
                        worktrees.create(project, None, task, "main")


class StopHookWindowsTest(unittest.TestCase):
    def test_restart_detached_uses_literal_win32_creation_flags(self):
        hook = load_script(HOOK, "chat_stop_windows")
        with mock.patch.object(hook.sys, "platform", "win32"), \
                mock.patch.object(hook.subprocess, "Popen") as popen:
            hook.restart_detached(Path("/tmp/proj"))
        kwargs = popen.call_args.kwargs
        self.assertEqual(kwargs["creationflags"], 0x00000200 | 0x08000000)
        self.assertNotIn("start_new_session", kwargs)
        with mock.patch.object(hook.sys, "platform", "linux"), \
                mock.patch.object(hook.subprocess, "Popen") as popen:
            hook.restart_detached(Path("/tmp/proj"))
        self.assertTrue(popen.call_args.kwargs["start_new_session"])


if __name__ == "__main__":
    unittest.main()
