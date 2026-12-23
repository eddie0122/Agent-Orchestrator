"""Windows chat launch, doctors, logs and bookkeeping, simulated on POSIX.

`compat.is_windows` is looked up at call time, so every Windows branch can be driven here
without a Windows machine. Only functions that do not call Win32 APIs are patched.
"""

import importlib.util
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path, PureWindowsPath
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import cli, compat, dispatch, models, session, sessions, worker  # noqa: E402
from aaagent.config import Config, project_config_path  # noqa: E402

FAKE_OC = ROOT / "tests" / "fake_opencode.py"
DS = "opencode-go/deepseek-v4.1-flash"
MODELS = "opencode-go/deepseek-v4.1-flash\nopencode-go/glm-5.3-flash\n"
HELP = "Usage: opencode\n  --standalone\n  --session, -s\n  --prompt\n"


def load_hook(name: str):
    path = ROOT / "claude" / "hooks" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"hook_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class Case(unittest.TestCase):
    """A temp project with the caller's environment restored afterwards."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.agent = self.project / ".aaagent"
        self.agent.mkdir()
        self._env = dict(os.environ)
        self.addCleanup(self.restore_env)
        os.environ.update({
            "AAAGENT_USER_CONFIG": str(Path(self.tmp.name) / "none.toml"),
            "AAAGENT_PROJECT": str(self.project),
            "AAAGENT_OPENCODE_BIN": str(FAKE_OC),
            "CLAUDE_CONFIG_DIR": str(Path(self.tmp.name) / "claude"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        os.environ.pop("CLAUDE_CODE_GIT_BASH_PATH", None)
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)

    def restore_env(self):
        os.environ.clear()
        os.environ.update(self._env)

    def config(self, text: str) -> None:
        project_config_path(self.project).write_text(text)


class HookCommandTest(Case):
    def test_windows_uses_forward_slashes(self):
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(session.sys, "executable",
                                  "C:\\Program Files\\Python311\\python.exe"), \
                mock.patch.object(session, "HOOKS",
                                  PureWindowsPath("C:\\aaagent\\claude\\hooks")):
            hook = session._hook("guard_edit.py")
        self.assertEqual(
            hook,
            "'C:/Program Files/Python311/python.exe' C:/aaagent/claude/hooks/guard_edit.py")

    def test_posix_is_unchanged(self):
        with mock.patch.object(compat, "is_windows", return_value=False), \
                mock.patch.object(session.sys, "executable", "/usr/bin/python3"):
            hook = session._hook("guard_edit.py")
        expected = (f"/usr/bin/python3 "
                    f"{shlex.quote(str(session.HOOKS / 'guard_edit.py'))}")
        self.assertEqual(hook, expected)


class OpenCodeChatWindowsTest(Case):
    def setUp(self):
        super().setUp()
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        session.init_project(self.project, Config.load(self.project))

    def test_opencode_env_holds_the_three_variables(self):
        cfg = Config.load(self.project)
        env = session.opencode_env(self.project, cfg)
        config_dir = self.project / ".aaagent" / "opencode-chat"
        self.assertEqual(list(env), ["PWD", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(env["PWD"], str(self.project))
        self.assertEqual(env["OPENCODE_CONFIG_DIR"], str(config_dir))
        self.assertEqual(json.loads(env["OPENCODE_CONFIG_CONTENT"]),
                         {"default_agent": "aaagent-orchestrator", "model": DS})

    def test_windows_command_has_no_env_prefix(self):
        cfg = Config.load(self.project)
        with mock.patch.object(compat, "is_windows", return_value=True):
            cmd = session.opencode_command(self.project, cfg, None, "ses_aaagent_test")
        self.assertEqual(cmd, [
            cfg.opencode_bin, "--standalone", "-s", "ses_aaagent_test", str(self.project),
        ])

    def test_posix_command_is_byte_identical(self):
        cfg = Config.load(self.project)
        with mock.patch.object(compat, "is_windows", return_value=False):
            cmd = session.opencode_command(self.project, cfg, None, "ses_aaagent_test")
        config_dir = self.project / ".aaagent" / "opencode-chat"
        env = session.opencode_env(self.project, cfg)
        self.assertEqual(cmd, [
            "env", f"PWD={self.project}", f"OPENCODE_CONFIG_DIR={config_dir}",
            f"OPENCODE_CONFIG_CONTENT={env['OPENCODE_CONFIG_CONTENT']}",
            cfg.opencode_bin, "--standalone", "-s", "ses_aaagent_test", str(self.project),
        ])

    def test_chat_env_posix_is_a_copy(self):
        cfg = Config.load(self.project)
        env = {"PATH": "/usr/bin"}
        with mock.patch.object(compat, "is_windows", return_value=False):
            out = session.chat_env(self.project, cfg, env)
        self.assertEqual(out, env)
        self.assertIsNot(out, env)

    def test_chat_env_windows_opencode_adds_the_config_variables(self):
        cfg = Config.load(self.project)
        env = {"PATH": "/usr/bin"}
        with mock.patch.object(compat, "is_windows", return_value=True):
            out = session.chat_env(self.project, cfg, env)
        self.assertEqual(out["PATH"], "/usr/bin")
        self.assertEqual(out["PWD"], str(self.project))
        self.assertEqual(out["OPENCODE_CONFIG_DIR"],
                         str(self.project / ".aaagent" / "opencode-chat"))
        self.assertIn("OPENCODE_CONFIG_CONTENT", out)

    def test_chat_env_windows_claude_turns_off_the_powershell_tool(self):
        cfg = types.SimpleNamespace(planner_model="sonnet")
        env = {"PATH": "/usr/bin"}
        with mock.patch.object(compat, "is_windows", return_value=True):
            out = session.chat_env(self.project, cfg, env)
        self.assertEqual(out["CLAUDE_CODE_USE_POWERSHELL_TOOL"], "0")
        self.assertEqual(out["PATH"], "/usr/bin")

    def test_missing_opencode_message_on_windows(self):
        self.config('[orchestrator]\nmodel = "opencode-go/missing"\n')
        missing = str(Path(self.tmp.name) / "no-opencode")
        with mock.patch.dict(os.environ, {"AAAGENT_OPENCODE_BIN": missing}):
            cfg = Config.load(self.project)
            with mock.patch.object(compat, "is_windows", return_value=True):
                with self.assertRaises(RuntimeError) as caught:
                    session.chat_command(self.project, cfg, None)
            with mock.patch.object(compat, "is_windows", return_value=False):
                with self.assertRaises(RuntimeError) as posix:
                    session.chat_command(self.project, cfg, None)
        self.assertIn("npm install -g @opencode/cli", str(caught.exception))
        self.assertIn("install.sh", str(posix.exception))


class RunChatTest(Case):
    def test_posix_calls_subprocess_directly_and_writes_no_pid(self):
        with mock.patch.object(compat, "is_windows", return_value=False), \
                mock.patch.object(session.subprocess, "call", return_value=3) as call:
            code = session._run_chat(self.project, ["claude", "x"], {"A": "1"})
        self.assertEqual(code, 3)
        call.assert_called_once_with(["claude", "x"], cwd=self.project, env={"A": "1"})
        self.assertFalse((self.agent / "chat.pid").exists())

    def test_windows_resolves_argv_writes_pid_and_removes_it(self):
        seen = {}

        def fake_call(argv, **kwargs):
            pid_file = self.agent / "chat.pid"
            seen["argv"] = argv
            seen["kwargs"] = kwargs
            seen["exists"] = pid_file.exists()
            seen["pid"] = pid_file.read_text()
            return 0

        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat, "resolve_argv",
                                  return_value=["C:/bin/node.exe", "cli.js"]) as resolve, \
                mock.patch.object(session.subprocess, "call", side_effect=fake_call):
            code = session._run_chat(self.project, ["opencode", "run"], {"A": "1"})
        self.assertEqual(code, 0)
        resolve.assert_called_once_with(["opencode", "run"])
        self.assertEqual(seen["argv"], ["C:/bin/node.exe", "cli.js"])
        self.assertEqual(seen["kwargs"], {"cwd": self.project, "env": {"A": "1"}})
        self.assertTrue(seen["exists"])
        self.assertEqual(seen["pid"], str(os.getpid()))
        self.assertFalse((self.agent / "chat.pid").exists())

    def test_windows_removes_the_pid_file_after_an_exception(self):
        pid_file = self.agent / "chat.pid"
        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat, "resolve_argv", side_effect=lambda argv: argv), \
                mock.patch.object(session.subprocess, "call",
                                  side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                session._run_chat(self.project, ["opencode"], {})
        self.assertFalse(pid_file.exists())

    def test_windows_leaves_another_pid_alone(self):
        pid_file = self.agent / "chat.pid"

        def fake_call(argv, **kwargs):
            pid_file.write_text("999999")
            return 0

        with mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(compat, "resolve_argv", side_effect=lambda argv: argv), \
                mock.patch.object(session.subprocess, "call", side_effect=fake_call):
            session._run_chat(self.project, ["opencode"], {})
        self.assertEqual(pid_file.read_text(), "999999")


class LaunchWindowsTest(Case):
    def setUp(self):
        super().setUp()
        self.cfg = mock.Mock(planner_model="sonnet", planner_backend="claude")
        self.patches = [
            mock.patch.object(session, "ensure_repo", return_value=self.project),
            mock.patch.object(session.Config, "load", return_value=self.cfg),
            mock.patch.object(session, "init_project"),
            mock.patch.object(session, "session_env", return_value={"PATH": "/usr/bin"}),
            mock.patch.object(session, "last_chat", return_value=None),
            mock.patch.object(session, "chat_command", return_value=["claude", "hello"]),
            mock.patch.object(session, "_run_chat", return_value=7),
        ]
        self.mocks = [p.start() for p in self.patches]
        for p in self.patches:
            self.addCleanup(p.stop)

    def test_windows_claude_chat_disables_the_powershell_tool(self):
        with mock.patch.object(compat, "is_windows", return_value=True):
            code = session.launch(self.project, manage_workers=False)
        self.assertEqual(code, 7)
        run_chat = self.mocks[6]
        self.assertEqual(run_chat.call_args.args[:2], (self.project, ["claude", "hello"]))
        env = run_chat.call_args.args[2]
        self.assertEqual(env["CLAUDE_CODE_USE_POWERSHELL_TOOL"], "0")
        self.assertEqual(env["PATH"], "/usr/bin")

    def test_posix_chat_env_is_unchanged(self):
        with mock.patch.object(compat, "is_windows", return_value=False):
            code = session.launch(self.project, manage_workers=False)
        self.assertEqual(code, 7)
        env = self.mocks[6].call_args.args[2]
        self.assertEqual(env, {"PATH": "/usr/bin"})
        self.assertNotIn("CLAUDE_CODE_USE_POWERSHELL_TOOL", env)

    def test_missing_claude_hint_names_install_ps1_on_windows(self):
        self.mocks[5].side_effect = RuntimeError("Claude Code CLI not found")
        for windows, expected, unexpected in ((True, "install.ps1", "install.sh"),
                                              (False, "install.sh", "install.ps1")):
            out = io.StringIO()
            with mock.patch.object(compat, "is_windows", return_value=windows), \
                    redirect_stdout(out):
                self.assertEqual(session.launch(self.project, manage_workers=False), 1)
            self.assertIn(expected, out.getvalue())
            self.assertNotIn(unexpected, out.getvalue())

    def test_tmux_launch_uses_run_chat_too(self):
        self.cfg.worker_names.return_value = []
        self.mocks[5].return_value = ["opencode", "-s", "x"]
        self.mocks[6].return_value = 0
        self.cfg.planner_model = DS
        with mock.patch.object(compat, "is_windows", return_value=False), \
                mock.patch.object(session.shutil, "which", return_value=None), \
                mock.patch.object(session, "chat_env",
                                  side_effect=lambda p, c, e, m=None: e), \
                mock.patch.object(session.worker, "start_background"), \
                mock.patch.object(session.worker, "stop_idle", return_value=([], [])):
            code = session.launch(self.project, manage_workers=True)
        self.assertEqual(code, 0)
        self.mocks[6].assert_called_once_with(
            self.project, ["opencode", "-s", "x"], {"PATH": "/usr/bin"})


class AtomicWriteTest(Case):
    def test_session_write_atomic_uses_compat_replace(self):
        path = self.project / ".aaagent" / "x.json"
        with mock.patch.object(session.compat, "replace", wraps=os.replace) as replace:
            session._write_atomic(path, "hello\n")
        self.assertEqual(path.read_text(), "hello\n")
        replace.assert_called_once()
        self.assertTrue(str(replace.call_args.args[0]).endswith(".tmp"))

    def test_restart_pending_chat_claims_with_compat_replace(self):
        pending = self.agent / "new-chat-pending.json"
        pending.write_text(json.dumps({"prompt": "go on"}) + "\n")
        with mock.patch.object(session.compat, "replace", wraps=os.replace) as replace, \
                mock.patch.object(session.attach, "owned_chat_pane", return_value="%9"), \
                mock.patch.object(session, "respawn_chat") as respawn:
            self.assertTrue(session.restart_pending_chat(self.project, delay=0))
        replace.assert_called_once()
        self.assertEqual(Path(replace.call_args.args[0]), pending)
        respawn.assert_called_once()

    def test_restart_pending_chat_returns_false_when_another_claimed_it(self):
        with mock.patch.object(session.compat, "replace",
                               side_effect=FileNotFoundError("gone")), \
                mock.patch.object(session, "respawn_chat") as respawn:
            self.assertFalse(session.restart_pending_chat(self.project, delay=0))
        respawn.assert_not_called()


class SessionsDispatchWindowsTest(Case):
    def test_sessions_writes_use_compat_replace(self):
        with mock.patch.object(sessions.compat, "replace", wraps=os.replace) as replace:
            sessions.record_start(self.project, "session-1", None)
            sessions._write_chat(self.project, {"session_id": "session-1"})
        self.assertEqual(replace.call_count, 2)
        self.assertEqual(sessions.load(self.project)["sessions"][0]["id"], "session-1")
        self.assertEqual(json.loads((self.agent / "chat.json").read_text())["session_id"],
                         "session-1")

    def test_dispatch_moves_a_result_file_with_compat_replace(self):
        logs = self.agent / "logs"
        res_file = worker.result_path(self.project, "job1")
        res_file.parent.mkdir(parents=True, exist_ok=True)
        res_file.write_text("{}")
        task = mock.Mock()
        task.edit_state.return_value = nullcontext({})
        task.logs = logs
        job = {"id": "job1", "phase": "commit", "round": 1, "worker": "worker1"}
        with mock.patch.object(dispatch.compat, "replace",
                               side_effect=RuntimeError("stop here")) as replace:
            with self.assertRaises(RuntimeError):
                dispatch._finalize(self.project, task, mock.Mock(), job, {"status": "ok"})
        self.assertEqual(Path(replace.call_args.args[0]), res_file)
        self.assertEqual(Path(replace.call_args.args[1]), logs / "job1.result.json")

    def test_dispatch_moves_an_invalid_review_with_compat_replace(self):
        task_dir = self.project / ".aaagent" / "tasks" / "001-x"
        task_dir.mkdir(parents=True)
        review = task_dir / "review-1.md"
        review.write_text("bad\n")
        task = mock.Mock()
        task.edit_state.return_value = nullcontext({})
        task.logs = task_dir / "logs"
        task.path = task_dir
        task.review.side_effect = lambda n: review
        job = {"id": "job1", "phase": "review", "round": 1, "worker": "worker1",
               "cwd": str(self.project)}
        result = {"status": "error", "error": "boom", "started": 1.0, "finished": 2.0}
        with mock.patch.object(dispatch.compat, "replace",
                               side_effect=RuntimeError("stop here")) as replace, \
                mock.patch.object(dispatch.worktrees, "workdir", return_value=self.project), \
                mock.patch.object(dispatch.gitutil, "head", return_value="abc"):
            with self.assertRaises(RuntimeError):
                dispatch._finalize(self.project, task, mock.Mock(), job, result)
        self.assertEqual(Path(replace.call_args.args[0]), review)
        self.assertEqual(Path(replace.call_args.args[1]),
                         task_dir / "review-1.invalid.md")


class RecordSessionHookTest(Case):
    def setUp(self):
        super().setUp()
        self.hook = load_hook("record_session")

    def chat_record(self) -> dict:
        return json.loads((self.agent / "chat.json").read_text())

    def test_record_chat_uses_compat_replace(self):
        with mock.patch.object(self.hook.compat, "replace", wraps=os.replace) as replace:
            self.hook.record_chat(self.agent, {"transcript_path": None}, "new-session")
        replace.assert_called_once()
        self.assertEqual(self.chat_record()["session_id"], "new-session")

    def test_record_chat_falls_back_to_os_replace_without_compat(self):
        with mock.patch.object(self.hook, "compat", None):
            self.hook.record_chat(self.agent, {"transcript_path": None}, "new-session")
        self.assertEqual(self.chat_record()["session_id"], "new-session")

    def test_previous_keeps_an_opencode_or_antigravity_chat_and_its_backend(self):
        for backend in ("opencode", "antigravity"):
            with self.subTest(backend=backend):
                old = {"session_id": f"{backend}-old", "transcript_path": None,
                       "at": "2026-12-01T10:00:00+0000", "backend": backend,
                       "previous": None}
                (self.agent / "chat.json").write_text(json.dumps(old))
                self.hook.record_chat(self.agent, {"transcript_path": None}, "claude-new")
                previous = self.chat_record()["previous"]
                self.assertEqual(previous, {
                    "session_id": f"{backend}-old", "transcript_path": None,
                    "at": "2026-12-01T10:00:00+0000", "backend": backend})

    def test_previous_copies_backend_for_a_used_claude_chat(self):
        transcript = Path(self.tmp.name) / "old.jsonl"
        transcript.write_text("{}\n")
        old = {"session_id": "claude-old", "transcript_path": str(transcript),
               "at": "2026-12-01T10:00:00+0000", "backend": "claude", "previous": None}
        (self.agent / "chat.json").write_text(json.dumps(old))
        self.hook.record_chat(self.agent, {"transcript_path": None}, "claude-new")
        self.assertEqual(self.chat_record()["previous"], {
            "session_id": "claude-old", "transcript_path": str(transcript),
            "at": "2026-12-01T10:00:00+0000", "backend": "claude"})

    def test_previous_drops_an_unused_claude_chat_without_transcript(self):
        old = {"session_id": "claude-old", "transcript_path": None,
               "at": "2026-12-01T10:00:00+0000", "previous": None}
        (self.agent / "chat.json").write_text(json.dumps(old))
        self.hook.record_chat(self.agent, {"transcript_path": None}, "claude-new")
        self.assertIsNone(self.chat_record()["previous"])


class LocalImagesHookTest(Case):
    def setUp(self):
        super().setUp()
        self.hook = load_hook("local_images")

    def test_write_json_uses_compat_replace(self):
        path = self.agent / "fetch" / "x.json"
        path.parent.mkdir(parents=True)
        with mock.patch.object(self.hook.compat, "replace", wraps=os.replace) as replace:
            self.hook._write_json(path, {"ok": True})
        replace.assert_called_once()
        self.assertEqual(json.loads(path.read_text()), {"ok": True})

    def test_write_json_falls_back_to_os_replace_without_compat(self):
        path = self.agent / "fetch" / "y.json"
        path.parent.mkdir(parents=True)
        with mock.patch.object(self.hook, "compat", None):
            self.hook._write_json(path, {"ok": True})
        self.assertEqual(json.loads(path.read_text()), {"ok": True})


class LogFollowTest(Case):
    def test_follows_appends_and_a_truncated_file_and_stops_on_ctrl_c(self):
        log = self.project / "worker.log"
        log.write_text("one\ntwo\nthree\n")
        out = _WakeOn("x\n")
        result = {}

        def run():
            result["code"] = cli._follow_log(log, 2, out=out)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(wait_until(lambda: "two\nthree\n" in out.text), out.text)
        self.assertNotIn("one", out.text)
        with log.open("ab") as handle:
            handle.write(b"four\n\xff\n")
        self.assertTrue(wait_until(lambda: "\ufffd\n" in out.text), out.text)
        log.write_text("x\n")
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("code"), 0)
        self.assertEqual(out.text, "two\nthree\nfour\n\ufffd\nx\n")

    def test_cmd_logs_follow_on_windows_uses_the_python_follower(self):
        log = self.project / "worker.log"
        log.write_text("hi\n")
        args = types.SimpleNamespace(worker="worker1", follow=True, lines=5)
        with mock.patch.object(cli, "project_root", return_value=self.project), \
                mock.patch.object(cli.worker, "log_file", return_value=log), \
                mock.patch.object(compat, "is_windows", return_value=True), \
                mock.patch.object(cli, "_follow_log", return_value=3) as follow:
            self.assertEqual(cli.cmd_logs(args), 3)
        follow.assert_called_once_with(log, 5)

    def test_cmd_logs_follow_on_posix_keeps_tail(self):
        log = self.project / "worker.log"
        log.write_text("hi\n")
        args = types.SimpleNamespace(worker="worker1", follow=True, lines=5)
        with mock.patch.object(cli, "project_root", return_value=self.project), \
                mock.patch.object(cli.worker, "log_file", return_value=log), \
                mock.patch.object(compat, "is_windows", return_value=False), \
                mock.patch.object(cli.subprocess, "call", return_value=0) as call:
            self.assertEqual(cli.cmd_logs(args), 0)
        call.assert_called_once_with(["tail", "-n", "5", "-f", str(log)])


class _WakeOn:
    """An output stream that raises KeyboardInterrupt once it sees `stop_on`."""

    def __init__(self, stop_on: str):
        self.text = ""
        self.stop_on = stop_on

    def write(self, text: str):
        self.text += text
        if self.stop_on in text:
            raise KeyboardInterrupt

    def flush(self):
        pass


class ResolveArgvTest(Case):
    def test_run_quiet_and_run_ok_resolve_the_argv(self):
        done = subprocess.CompletedProcess(["x"], 0, stdout="out\n")
        with mock.patch.object(compat, "resolve_argv", return_value=["RESOLVED"]) as resolve, \
                mock.patch.object(cli.subprocess, "run", return_value=done) as run:
            self.assertEqual(cli._run_quiet(["opencode", "models"], 5), "out\n")
            self.assertTrue(cli._run_ok(["agy", "login", "--status"], 5))
        self.assertEqual(resolve.call_args_list, [
            mock.call(["opencode", "models"]), mock.call(["agy", "login", "--status"])])
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         [["RESOLVED"], ["RESOLVED"]])

    def test_models_probes_resolve_the_argv(self):
        done = subprocess.CompletedProcess(["x"], 0, stdout="")
        cfg = types.SimpleNamespace(opencode_bin="opencode")
        with mock.patch.object(models.compat, "resolve_argv", return_value=["RESOLVED"]) as resolve, \
                mock.patch.object(models.subprocess, "run", return_value=done):
            models.worker_choices(cfg)
            with mock.patch.object(models.backends, "find_agy", return_value="agy"):
                models.antigravity_choices(cfg)
            models.worker_thinking_choices(cfg, "opencode-go/x")
        self.assertEqual(resolve.call_args_list, [
            mock.call(["opencode", "models"]), mock.call(["agy", "models"]),
            mock.call(["opencode", "api", "GET", "/api/model"])])


class ModelsWindowsTest(Case):
    def test_set_sandbox_on_windows_warns_there_is_no_os_sandbox(self):
        with mock.patch.object(compat, "is_windows", return_value=True):
            notes = models.set_sandbox(self.project, False, "on")
        warning = next(note for note in notes if note.startswith("warning:"))
        self.assertIn("no OS sandbox is available on native Windows", warning)
        self.assertIn("aaagent sandbox off", warning)
        self.assertIn("WSL2", warning)
        self.assertNotIn("bwrap", " ".join(notes))


class DoctorWindowsTest(Case):
    def setUp(self):
        super().setUp()
        self.cwd = Path.cwd()
        os.chdir(self.project)
        self.addCleanup(os.chdir, self.cwd)
        self.home = Path(self.tmp.name) / "home"
        agents = self.home / ".config" / "opencode" / "agents"
        agents.mkdir(parents=True)
        for name in ("aaagent-worker", "aaagent-committer", "aaagent-reviewer"):
            (agents / f"{name}.md").write_text("agent\n")
        self.home_patch = mock.patch.object(Path, "home", return_value=self.home)
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)
        self.git_root = Path(self.tmp.name) / "Git"
        (self.git_root / "cmd").mkdir(parents=True)
        (self.git_root / "cmd" / "git.exe").write_text("")

    def git_exe(self) -> str:
        return str(self.git_root).replace("/", "\\") + "\\cmd\\git.exe"

    def make_bash(self) -> str:
        bash = self.git_root / "bin" / "bash.exe"
        bash.parent.mkdir(parents=True, exist_ok=True)
        bash.write_text("")
        return str(bash)

    def doctor(self, config: str = "", git: str | None = None,
               opencode: str | None = "/fake/opencode", claude: str | None = None,
               resolve=None, has_curses: bool = True):
        if config:
            self.config(config)
        calls = []

        def fake_run(argv, *args, **kwargs):
            argv = list(argv)
            calls.append(argv)
            stdout = ""
            if "auth" in argv and "list" in argv:
                stdout = "OpenCode Go\n"
            elif "auth" in argv and "status" in argv:
                stdout = json.dumps({"loggedIn": True})
            elif "models" in argv:
                stdout = MODELS
            elif "--help" in argv:
                stdout = HELP
            elif "--version" in argv:
                stdout = "opencode v2.2.7"
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

        git_path = git if git is not None else self.git_exe()

        def fake_which(name):
            if name == "git":
                return git_path
            if name == "opencode":
                return opencode
            return None

        out = io.StringIO()
        patches = [
            mock.patch.object(compat, "is_windows", return_value=True),
            mock.patch.object(cli.subprocess, "run", side_effect=fake_run),
            mock.patch.object(cli.shutil, "which", side_effect=fake_which),
            mock.patch.object(cli, "_has_curses", return_value=has_curses),
            mock.patch.object(session, "find_claude", return_value=claude),
            mock.patch.object(cli.backends, "worker_claude", return_value=claude),
        ]
        if resolve is not None:
            patches.append(mock.patch.object(compat, "resolve_argv", side_effect=resolve))
        for patch in patches:
            patch.start()
        try:
            with redirect_stdout(out):
                code = cli.cmd_doctor(None)
        finally:
            for patch in reversed(patches):
                patch.stop()
        return code, out.getvalue(), calls

    @staticmethod
    def line_with(out: str, text: str) -> str:
        return next(line for line in out.splitlines() if text in line)

    def test_opencode_hint_on_windows_is_npm(self):
        self.make_bash()
        missing = str(Path(self.tmp.name) / "no-opencode")
        with mock.patch.dict(os.environ, {"AAAGENT_OPENCODE_BIN": missing}):
            code, out, _ = self.doctor(f'[orchestrator]\nmodel = "{DS}"\n', opencode=None)
        self.assertEqual(code, 1, out)
        self.assertIn("npm install -g @opencode/cli", out)
        self.assertNotIn("curl -fsSL", out)

    def test_claude_hint_on_windows_is_install_ps1(self):
        self.make_bash()
        code, out, _ = self.doctor(claude=None)
        self.assertEqual(code, 1, out)
        self.assertIn("install.ps1", out)
        self.assertNotIn("install.sh", out)

    def test_git_bash_is_required_for_a_claude_planner(self):
        code, out, _ = self.doctor(claude=None)
        self.assertEqual(code, 1, out)
        line = self.line_with(out, "Git Bash (Claude Code hooks)")
        self.assertTrue(line.strip().startswith("FAIL"), out)
        self.assertIn("install Git for Windows", out)

    def test_git_bash_next_to_git_is_found(self):
        bash = self.make_bash()
        code, out, _ = self.doctor(f'[orchestrator]\nmodel = "{DS}"\n', claude=None)
        self.assertEqual(code, 0, out)
        line = self.line_with(out, "Git Bash (Claude Code hooks)")
        self.assertTrue(line.strip().startswith("ok"), out)
        self.assertIn(bash.replace("\\", "/"), line)

    def test_git_bash_is_optional_when_no_claude_model_is_used(self):
        code, out, _ = self.doctor(f'[orchestrator]\nmodel = "{DS}"\n', claude=None)
        self.assertEqual(code, 0, out)
        line = self.line_with(out, "Git Bash (Claude Code hooks)")
        self.assertTrue(line.strip().startswith("warn"), out)

    def test_git_bash_in_env_is_found(self):
        bash = Path(self.tmp.name) / "custom" / "bash.exe"
        bash.parent.mkdir(parents=True)
        bash.write_text("")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_GIT_BASH_PATH": str(bash)}):
            code, out, _ = self.doctor(f'[orchestrator]\nmodel = "{DS}"\n', claude=None)
        self.assertEqual(code, 0, out)
        line = self.line_with(out, "Git Bash (Claude Code hooks)")
        self.assertTrue(line.strip().startswith("ok"), out)
        self.assertIn(str(bash), line)

    def test_sandbox_on_windows_fails_once_and_skips_bwrap_and_socat(self):
        self.make_bash()
        code, out, _ = self.doctor(
            f'[orchestrator]\nmodel = "{DS}"\n[workers]\nsandbox = "on"\n')
        self.assertEqual(code, 1, out)
        self.assertIn("no OS sandbox is available on native Windows", out)
        self.assertIn("aaagent sandbox off", out)
        self.assertIn("WSL2", out)
        self.assertNotIn("bwrap", out)
        self.assertNotIn("socat", out)

    def test_tmux_is_an_info_line_and_curses_is_a_check(self):
        self.make_bash()
        code, out, _ = self.doctor(f'[orchestrator]\nmodel = "{DS}"\n', has_curses=False)
        self.assertEqual(code, 0, out)
        self.assertIn("info  tmux is not available on Windows: workers run in the background", out)
        line = self.line_with(out, "curses (dashboard)")
        self.assertTrue(line.strip().startswith("warn"), out)
        self.assertIn("python -m pip install windows-curses", out)

    def test_claude_auth_status_resolves_argv(self):
        self.make_bash()
        resolved = []

        def fake_resolve(argv):
            resolved.append(list(argv))
            return [f"C:/resolved/{os.path.basename(argv[0])}", *argv[1:]]

        code, out, calls = self.doctor(claude="/usr/bin/claude", resolve=fake_resolve)
        self.assertEqual(code, 0, out)
        self.assertIn(["/usr/bin/claude", "auth", "status"], resolved)
        self.assertIn(["C:/resolved/claude", "auth", "status"], calls)


if __name__ == "__main__":
    unittest.main()
