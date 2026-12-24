"""The Google Antigravity backend (`agy -p`) for workers and the reviewer."""

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import backends, cli, dispatch, models, sandbox, session, tasks, worker  # noqa: E402
from aaagent.config import (PLANNER_THINKING, Config, infer_backend,  # noqa: E402
                            project_config_path)

FAKE_OC = ROOT / "tests" / "fake_opencode.py"
FAKE_CLAUDE = ROOT / "tests" / "fake_claude.py"
FAKE_AGY = ROOT / "tests" / "fake_agy.py"
DS = "opencode-go/deepseek-v4.1-flash"
NEON = "antigravity/gemini-4-neon-high"
NEON_LOW = "antigravity/gemini-4-neon-low"

PLAN = """---
task: x
worker:
---
# Goal
Append the model name to work.txt.
"""


class AntigravityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.args_log = Path(self.tmp.name) / "agy-args.jsonl"
        self.oc_args_log = Path(self.tmp.name) / "oc-args.jsonl"
        self.claude_args_log = Path(self.tmp.name) / "claude-args.jsonl"
        self.env_backup = dict(os.environ)
        os.environ.update({
            "AAAGENT_OPENCODE_BIN": str(FAKE_OC),
            "AAAGENT_CLAUDE_BIN": str(FAKE_CLAUDE),
            "AAAGENT_AGY_BIN": str(FAKE_AGY),
            "AAAGENT_USER_CONFIG": str(Path(self.tmp.name) / "none.toml"),
            "FAKE_AGY_ARGS_LOG": str(self.args_log),
            "FAKE_AGY_FAIL": "", "FAKE_AGY_NOREPORT": "", "FAKE_AGY_REVIEW": "",
            "FAKE_AGY_NOREVIEW": "", "FAKE_AGY_LOGIN_FAIL": "",
            "FAKE_OC_ARGS_LOG": str(self.oc_args_log),
            "FAKE_CLAUDE_ARGS_LOG": str(self.claude_args_log),
            "AAAGENT_PROJECT": str(self.project),
            "CLAUDE_CONFIG_DIR": str(Path(self.tmp.name) / "claude"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        self.git("init", "-q")
        (self.project / "README.md").write_text("hi\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")
        session.init_project(self.project, Config.load(self.project))
        self.cwd = Path.cwd()
        os.chdir(self.project)

    def tearDown(self):
        for name in ("worker1", "worker2", "reviewer"):
            worker.stop(self.project, name)
        for _ in range(50):
            if not any(worker.worker_pid(self.project, n)
                       for n in ("worker1", "worker2", "reviewer")):
                break
            time.sleep(0.1)
        os.chdir(self.cwd)
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    # -- helpers -------------------------------------------------------------

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.project, check=True,
                              capture_output=True, text=True).stdout

    def config(self, text: str) -> None:
        project_config_path(self.project).write_text(text)

    def new_task(self, title="add work") -> tasks.Task:
        task = tasks.create(self.project, title)
        task.plan.write_text(PLAN)
        return task

    def job(self, phase="implement", **kw) -> dict:
        report = self.project / ".aaagent" / "tasks" / "001-x" / "report-1.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        job = {
            "id": "j1", "task": "001-x", "phase": phase, "round": 1, "worker": "worker1",
            "model": NEON, "thinking": "", "agent": "aaagent-worker",
            "prompt": f"Write your report to: {report}\nround: 1\n",
            "log": str(report.parent / "log.jsonl"), "timeout": 30,
        }
        job.update(kw)
        return job

    def calls(self) -> list[list[str]]:
        if not self.args_log.exists():
            return []
        return [json.loads(line) for line in self.args_log.read_text().splitlines()]

    def run_dispatch(self, task, **kw) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = dispatch.dispatch(self.project, task.id, **kw)
        return code, buf.getvalue()

    def cli(self, *argv) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(list(argv))
        return code, buf.getvalue()

    # -- 1. inference, binary discovery -------------------------------------

    def test_infer_backend_and_explicit_backend(self):
        self.assertEqual(infer_backend(NEON), "antigravity")
        self.assertEqual(infer_backend("gemini-4-neon-high"), "antigravity")
        self.assertEqual(infer_backend("google/gemini-4-neon-high"), "opencode")
        self.assertEqual(infer_backend(DS), "opencode")
        self.assertEqual(infer_backend("sonnet"), "claude")

        self.config(f'[workers.worker1]\nmodel = "{NEON}"\n'
                    f'[reviewer]\nmodel = "{NEON_LOW}"\n')
        cfg = Config.load(self.project)
        self.assertEqual(cfg.worker_backend("worker1"), "antigravity")
        self.assertEqual(cfg.reviewer_backend, "antigravity")
        self.config(f'[workers.worker1]\nmodel = "sonnet"\nbackend = "antigravity"\n')
        self.assertEqual(Config.load(self.project).worker_backend("worker1"), "antigravity")
        self.assertEqual(backends.antigravity_slug(NEON), "gemini-4-neon-high")
        self.assertEqual(backends.antigravity_slug("gemini-4-neon-low"), "gemini-4-neon-low")

    def test_find_agy_precedence_and_fallbacks(self):
        cfg = Config.load(self.project)
        self.assertEqual(backends.find_agy(cfg), str(FAKE_AGY))
        os.environ["AAAGENT_AGY_BIN"] = str(Path(self.tmp.name) / "missing")
        self.assertIsNone(backends.find_agy(cfg), "a configured path must be a file")
        cfg.data["workers"]["agy_bin"] = str(FAKE_AGY)
        self.assertIsNone(backends.find_agy(cfg), "env wins over config")
        os.environ.pop("AAAGENT_AGY_BIN", None)
        self.assertEqual(backends.find_agy(cfg), str(FAKE_AGY))

        cfg.data["workers"]["agy_bin"] = ""
        home = Path(self.tmp.name) / "home"
        (home / ".local" / "bin").mkdir(parents=True)
        local = home / ".local" / "bin" / "agy"
        local.write_text("#!/bin/sh\n")
        with mock.patch.object(backends.shutil, "which", return_value=None), \
                mock.patch.object(Path, "home", return_value=home), \
                mock.patch.object(backends, "is_macos", return_value=False):
            self.assertEqual(backends.find_agy(cfg), str(local))
            local.unlink()
            self.assertIsNone(backends.find_agy(cfg))
        with mock.patch.object(backends.shutil, "which", return_value="/usr/bin/agy"), \
                mock.patch.object(Path, "home", return_value=home):
            self.assertEqual(backends.find_agy(cfg), "/usr/bin/agy")
        mac = Path(self.tmp.name) / "opt" / "homebrew" / "bin" / "agy"
        with mock.patch.object(backends.shutil, "which", return_value=None), \
                mock.patch.object(Path, "home", return_value=home), \
                mock.patch.object(backends, "MACOS_AGY_FALLBACKS", (str(mac),)), \
                mock.patch.object(backends, "is_macos", return_value=True):
            self.assertIsNone(backends.find_agy(cfg))
            mac.parent.mkdir(parents=True)
            mac.write_text("#!/bin/sh\n")
            self.assertEqual(backends.find_agy(cfg), str(mac))

    # -- 2. argv -------------------------------------------------------------

    def test_command_flags_prompt_and_session(self):
        cfg = Config.load(self.project)
        job = self.job(thinking="high", session="agy:c3b6-1234")
        cmd = backends.command(job, cfg, project=self.project)
        self.assertEqual(cmd[0], str(FAKE_AGY))
        self.assertEqual(cmd[1], "-p")
        system = backends.agent_prompt("aaagent-worker")
        self.assertIn("unattended implementation worker", system)
        self.assertEqual(cmd[2], f"{system}\n\n{job['prompt']}")
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-neon-high")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        self.assertEqual(cmd[cmd.index("--conversation") + 1], "c3b6-1234")
        self.assertIn("--mode", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "accept-edits")
        self.assertIn("--disable-slash-commands", cmd)
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertIn("permissions", settings)
        self.assertNotIn("--add-dir", cmd)

    def test_command_worktree_adds_project_task_dir(self):
        cfg = Config.load(self.project)
        wt = self.project / "wt"
        wt.mkdir()
        job = self.job(cwd=str(wt))
        cmd = backends.command(job, cfg, project=self.project)
        self.assertEqual(cmd[cmd.index("--add-dir") + 1],
                         str(self.project / ".aaagent" / "tasks" / "001-x"))
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertIn(f"read_file({(self.project / '.aaagent' / 'tasks' / '001-x').resolve()})",
                      settings["permissions"]["allow"])

    def test_command_without_the_binary(self):
        cfg = Config.load(self.project)
        os.environ.pop("AAAGENT_AGY_BIN", None)
        cfg.data["workers"]["agy_bin"] = str(Path(self.tmp.name) / "no-agy")
        with mock.patch.object(backends.shutil, "which", return_value=None), \
                mock.patch.object(backends, "is_macos", return_value=False):
            with self.assertRaises(FileNotFoundError) as caught:
                backends.command(self.job(), cfg)
        self.assertIn("https://antigravity.google/docs/cli/", str(caught.exception))
        self.assertIn("workers.agy_bin", str(caught.exception))

    # -- 3. settings ---------------------------------------------------------

    def settings(self, phase="implement", sandboxed=False, **kw):
        project = self.project
        workdir = Path(kw.pop("cwd", str(project)))
        task_id = kw.pop("task", "001-x")
        cfg = Config.load(project)
        return backends.antigravity_settings(phase, project, workdir, task_id, cfg, sandboxed)

    def test_settings_deny_dangerous_commands_in_every_phase(self):
        for phase in ("implement", "fix", "review", "commit"):
            with self.subTest(phase):
                deny = self.settings(phase)["permissions"]["deny"]
                for cmd in ("git push", "git reset", "sudo", "docker compose down"):
                    self.assertIn(f"command({cmd})", deny)
                for verb in ("push", "reset", "rebase", "clean", "stash", "checkout", "switch"):
                    self.assertIn(
                        f"command(regex:{backends._antigravity_git_subcommand_regex(verb)})", deny)
                if phase != "commit":
                    self.assertIn("command(git commit)", deny)
                    self.assertIn(
                        "command(regex:" + backends._antigravity_git_subcommand_regex("commit")
                        + ")", deny)
        deny = self.settings("commit")["permissions"]["deny"]
        self.assertIn("command(git commit --amend)", deny)
        self.assertIn("command(git add -A)", deny)
        self.assertIn("command(git add --all)", deny)
        self.assertIn("command(git add .)", deny)

    def test_settings_git_regex_matches_only_subcommand(self):
        for phase in ("implement", "commit"):
            with self.subTest(phase):
                deny = self.settings(phase)["permissions"]["deny"]
                regexes = [rule[len("command(regex:"):-1] for rule in deny
                           if rule.startswith("command(regex:")]
                dangerous = [p for p in regexes if " commit(" not in p]
                self.assertEqual(len(dangerous), len(backends.ANTIGRAVITY_DENIED_GIT_VERBS))

                def matches(line, patterns=dangerous):
                    return any(re.fullmatch(pattern, line) for pattern in patterns)

                for line in ("git push", "git push origin main", "git -C /x push",
                             "git -c a=b push", "git --no-pager reset --hard"):
                    self.assertTrue(matches(line), (phase, line))
                for line in ('git commit -m "fix: reset the form"', "git log --grep push",
                             "git diff -- clean", 'git -C /x commit -m "clean up push code"'):
                    self.assertFalse(matches(line), (phase, line))
                if phase == "commit":
                    self.assertFalse(matches('git commit -m "feat: x"', regexes),
                                     "the commit phase must allow git commit")
                else:
                    self.assertTrue(matches("git -C /x commit -m ok", regexes))
                    self.assertFalse(matches("git log --grep commit", regexes))

    def test_settings_hide_secrets_in_every_phase(self):
        (self.project / ".env").write_text("SECRET=1\n")
        (self.project / ".env.local").write_text("SECRET=2\n")
        (self.project / ".env.example").write_text("SECRET=\n")
        for phase in ("implement", "fix", "review", "commit"):
            with self.subTest(phase):
                deny = self.settings(phase)["permissions"]["deny"]
                self.assertIn(f"read_file({(self.project / '.env').resolve()})", deny)
                self.assertIn(f"read_file({(self.project / '.env.local').resolve()})", deny)
                self.assertNotIn(f"read_file({(self.project / '.env.example').resolve()})", deny)

    def test_settings_implement_and_fix(self):
        task = self.new_task()
        task.report(1).write_text("report\n")
        task.review(1).write_text("review\n")
        (self.project / ".aaagent" / "lessons.md").write_text("lesson\n")
        (self.project / ".aaagent" / "config.toml").write_text("")
        for phase in ("implement", "fix"):
            with self.subTest(phase):
                s = self.settings(phase, task=task.id)
                allow, deny = s["permissions"]["allow"], s["permissions"]["deny"]
                self.assertIn("command(*)", allow)
                self.assertIn(f"read_file({self.project.resolve()})", allow)
                self.assertIn(f"write_file({self.project.resolve()})", allow)
                for path in (task.plan, task.review(1), task.state_file,
                             self.project / ".aaagent" / "config.toml",
                             self.project / ".aaagent" / "lessons.md"):
                    self.assertIn(f"write_file({path.resolve()})", deny, path)
                self.assertNotIn("enableTerminalSandbox", s)

    def test_settings_review_can_write_review_but_not_project_files(self):
        task = self.new_task()
        task.report(1).write_text("report\n")
        (self.project / "src").mkdir()
        (self.project / "src" / "app.py").write_text("code\n")
        s = self.settings("review", task=task.id)
        allow, deny = s["permissions"]["allow"], s["permissions"]["deny"]
        self.assertIn("command(*)", allow)
        self.assertIn(f"read_file({self.project.resolve()})", allow)
        self.assertIn(f"write_file({task.path.resolve()})", allow)
        for path in (self.project / "README.md", self.project / "src",
                     task.plan, task.report(1), task.state_file,
                     self.project / ".aaagent" / "config.toml"):
            self.assertIn(f"write_file({path.resolve()})", deny, path)
        self.assertNotIn(f"write_file({task.review(1).resolve()})", deny,
                         "the reviewer must be able to write its review-N.md")

    def test_settings_commit_is_read_only_and_runs_only_safe_git(self):
        s = self.settings("commit", sandboxed=True)
        allow, deny = s["permissions"]["allow"], s["permissions"]["deny"]
        self.assertEqual(allow, [f"command({c})" for c in backends.ANTIGRAVITY_COMMIT_ALLOW]
                         + [f"read_file({self.project.resolve()})"])
        self.assertIn("write_file(*)", deny)
        self.assertNotIn("command(*)", allow)
        self.assertNotIn("enableTerminalSandbox", s)
        self.assertNotIn("toolPermission", s)

    def test_settings_sandboxed_uses_agy_terminal_sandbox(self):
        s = self.settings("implement", sandboxed=True)
        allow = s["permissions"]["allow"]
        self.assertNotIn("command(*)", allow)
        self.assertTrue(s["enableTerminalSandbox"])
        self.assertEqual(s["toolPermission"], "proceed-in-sandbox")
        self.assertIn(f"write_file({self.project.resolve()})", allow)

    def test_settings_sandboxed_honours_sandbox_config(self):
        home, writable = Path(self.tmp.name) / "home", Path(self.tmp.name) / "writable"
        (home / ".cache").mkdir(parents=True)
        writable.mkdir()
        (self.project / "secrets.txt").write_text("SECRET=1\n")
        (self.project / ".env").write_text("SECRET=2\n")
        self.config('[workers]\n'
                    'sandbox_hide = ["secrets.txt", ".env"]\n'
                    'sandbox_allowed_domains = ["example.com", "api.test"]\n'
                    f'sandbox_writable = ["~/.cache", "{writable}"]\n')
        cfg = Config.load(self.project)
        secret = f"read_file({(self.project / 'secrets.txt').resolve()})"
        env = f"read_file({(self.project / '.env').resolve()})"
        with mock.patch.dict(os.environ, {"HOME": str(home)}), \
                mock.patch.object(Path, "home", return_value=home):
            for phase in ("implement", "fix", "review"):
                with self.subTest(phase):
                    s = backends.antigravity_settings(phase, self.project, self.project,
                                                      "001-x", cfg, True)
                    allow, deny = s["permissions"]["allow"], s["permissions"]["deny"]
                    self.assertIn(secret, deny)
                    self.assertIn(env, deny)
                    self.assertEqual(deny.count(env), 1, "no duplicate hidden-file rules")
                    self.assertIn("read_url(example.com)", allow)
                    self.assertIn("read_url(api.test)", allow)
                    self.assertIn(f"write_file({(home / '.cache').resolve()})", allow)
                    self.assertIn(f"write_file({writable.resolve()})", allow)
            s = backends.antigravity_settings("implement", self.project, self.project,
                                              "001-x", cfg, False)
            allow, deny = s["permissions"]["allow"], s["permissions"]["deny"]
            self.assertNotIn(secret, deny)
            self.assertNotIn("read_url(example.com)", allow)
            self.assertNotIn(f"write_file({(home / '.cache').resolve()})", allow)
            self.assertNotIn(f"write_file({writable.resolve()})", allow)

    def test_settings_cover_both_task_folders_in_a_worktree(self):
        wt = self.project / "wt"
        (wt / ".aaagent" / "tasks" / "001-x").mkdir(parents=True)
        (wt / "code.py").write_text("x\n")
        (self.project / ".aaagent" / "config.toml").write_text("")
        (wt / ".aaagent" / "config.toml").write_text("")
        for phase in ("implement", "review"):
            with self.subTest(phase):
                s = self.settings(phase, cwd=wt)
                allow, deny = s["permissions"]["allow"], s["permissions"]["deny"]
                self.assertIn(f"write_file({(wt / '.aaagent' / 'tasks' / '001-x').resolve()})", allow)
                self.assertIn(f"write_file({(self.project / '.aaagent' / 'tasks' / '001-x').resolve()})", allow)
                self.assertIn(f"write_file({(self.project / '.aaagent' / 'tasks' / '001-x' / 'state.json').resolve()})", deny)
                self.assertIn(f"write_file({(wt / '.aaagent' / 'tasks' / '001-x' / 'state.json').resolve()})", deny)
                if phase == "implement":
                    self.assertIn(f"write_file({(self.project / '.aaagent' / 'config.toml').resolve()})", deny)
                    self.assertIn(f"write_file({(wt / '.aaagent' / 'config.toml').resolve()})", deny)

    # -- 4. events -----------------------------------------------------------

    def test_read_event_session_tokens_and_errors(self):
        conv = "c3b6-1234"
        init = {"event": "init", "conversation_id": conv,
                "init": {"cwd": str(self.project), "tools": ["run_command"]}}
        self.assertEqual(backends.read_event("antigravity", init),
                         {"session": "agy:" + conv, "error": None, "input": 0, "output": 0})
        step = {"event": "step_update", "step_update": {
            "conversation_id": conv, "step_index": 4, "state": "DONE", "step_type": "tool",
            "usage": {"input_tokens": 900, "output_tokens": 90}}}
        self.assertEqual(backends.read_event("antigravity", step),
                         {"session": "agy:" + conv, "error": None, "input": 0, "output": 0})
        res = {"event": "result", "result": {
            "conversation_id": conv, "status": "SUCCESS",
            "usage": {"input_tokens": 10418, "output_tokens": 589,
                      "thinking_tokens": 551, "cache_read_tokens": 8113,
                      "total_tokens": 11007}}}
        self.assertEqual(backends.read_event("antigravity", res),
                         {"session": "agy:" + conv, "error": None,
                          "input": 10418, "output": 589})
        bad = {"event": "result", "result": {"status": "ERROR", "error": "model overloaded"}}
        self.assertEqual(backends.read_event("antigravity", bad)["error"], "model overloaded")
        status_only = {"event": "result", "result": {"status": "CANCELED"}}
        self.assertEqual(backends.read_event("antigravity", status_only)["error"],
                         "antigravity ended with status CANCELED")
        empty = {"event": "init", "conversation_id": ""}
        self.assertIsNone(backends.read_event("antigravity", empty)["session"])

    def test_describe_steps_and_results(self):
        path = str(self.project / "src" / "app.py")
        done = {"event": "step_update", "step_update": {
            "conversation_id": "c1", "step_index": 3, "state": "DONE",
            "step_type": "tool", "tool_name": "write_file",
            "tool_info": {"name": "write_file", "parameters": {"Path": path}, "output": "ok"}}}
        line = backends.describe("antigravity", done, self.project)
        self.assertIn("write_file", line)
        self.assertIn("src/app.py", line)
        self.assertNotIn(str(self.project), line)
        failed = {"event": "step_update", "step_update": {
            "conversation_id": "c1", "step_index": 4, "state": "DONE",
            "step_type": "tool", "tool_name": "run_command",
            "tool_info": {"name": "run_command", "parameters": {"CommandLine": "make"},
                          "error": {"type": "tool_error", "message": "exit 2"}}}}
        line = backends.describe("antigravity", failed, self.project)
        self.assertIn("run_command", line)
        self.assertIn("✗", line)
        self.assertIn("exit 2", line)
        said = {"event": "step_update", "step_update": {
            "conversation_id": "c1", "step_index": 5, "state": "DONE",
            "step_type": "agent_response", "text_delta": "almost done"}}
        self.assertIn("almost done", backends.describe("antigravity", said, self.project))
        active = {"event": "step_update", "step_update": {
            "conversation_id": "c1", "step_index": 5, "state": "ACTIVE",
            "step_type": "agent_response", "text_delta": "partial"}}
        self.assertIsNone(backends.describe("antigravity", active, self.project))
        ok = {"event": "result", "result": {"status": "SUCCESS",
                                            "response": "All done and verified.\n"}}
        self.assertIn("» All done and verified.", backends.describe("antigravity", ok, self.project))
        blank = {"event": "result", "result": {"status": "SUCCESS", "response": "\n"}}
        self.assertIsNone(backends.describe("antigravity", blank, self.project))
        err = {"event": "result", "result": {"status": "ERROR", "error": "bad key"}}
        self.assertIn("bad key", backends.describe("antigravity", err, self.project))
        self.assertIsNone(backends.describe("antigravity", {"event": "init"}, self.project))

    def test_session_fits_across_backend_switches(self):
        uuid = "0f9c2f7e-7a4b-4c2d-9d21-1a2b3c4d5e6f"
        self.assertTrue(backends.session_fits("antigravity", "agy:" + uuid))
        self.assertFalse(backends.session_fits("antigravity", uuid))
        self.assertFalse(backends.session_fits("antigravity", "ses_1"))
        self.assertFalse(backends.session_fits("antigravity", None))
        self.assertFalse(backends.session_fits("claude", "agy:" + uuid))
        self.assertTrue(backends.session_fits("claude", uuid))
        self.assertFalse(backends.session_fits("opencode", "agy:" + uuid))
        self.assertTrue(backends.session_fits("opencode", "ses_1"))

    # -- 5. choices, notes, thinking, planner --------------------------------

    def test_antigravity_choices_and_thinking(self):
        cfg = Config.load(self.project)
        choices = models.antigravity_choices(cfg)
        self.assertEqual(choices, [NEON, "antigravity/gemini-4-neon-low",
                                   "antigravity/gemini-4-neon-medium"])
        names = models.new_worker_choices(cfg)
        self.assertIn(NEON, names)
        self.assertIn("sonnet", names)
        self.assertIn(DS, names)
        self.assertEqual(len(names), len(set(names)))
        self.assertIn(NEON, models.choices(cfg, models.PLANNER))
        self.config(f'[workers.worker1]\nmodel = "{NEON}"\n'
                    f'[reviewer]\nmodel = "{NEON_LOW}"\n')
        cfg = Config.load(self.project)
        self.assertEqual(models.thinking_choices(cfg, "worker1"), PLANNER_THINKING)
        self.assertEqual(models.thinking_choices(cfg, models.REVIEWER), PLANNER_THINKING)

    def test_antigravity_choices_filter_bad_lines_and_failures(self):
        cfg = Config.load(self.project)
        fake = Path(self.tmp.name) / "bad_agy.py"
        fake.write_text('#!/usr/bin/env python3\nimport sys\n'
                        'if sys.argv[1:] == ["models"]:\n'
                        '    print("gemini-4-neon-high            Gemini Neon (High)")\n'
                        '    print("bad/slug                     Bad")\n'
                        '    print("naked-slug")\n'
                        '    print("-invalid                     Bad")\n'
                        '    sys.exit(0)\n'
                        'sys.exit(1)\n')
        fake.chmod(0o755)
        os.environ.pop("AAAGENT_AGY_BIN", None)
        cfg.data["workers"]["agy_bin"] = str(fake)
        self.assertEqual(models.antigravity_choices(cfg), [NEON])
        cfg.data["workers"]["agy_bin"] = str(Path(self.tmp.name) / "missing")
        self.assertEqual(models.antigravity_choices(cfg), [])
        cfg.data["workers"]["agy_bin"] = str(fake)
        fake.write_text('#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n')
        self.assertEqual(models.antigravity_choices(cfg), [])

    def test_model_notes_and_planner(self):
        code, out = self.cli("model", "worker1", NEON)
        self.assertEqual(code, 0, out)
        self.assertIn("Google Antigravity (agy -p)", out)
        self.assertNotIn("warning", out)
        self.assertEqual(Config.load(self.project).worker_backend("worker1"), "antigravity")

        code, out = self.cli("reviewer", NEON_LOW)
        self.assertEqual(code, 0, out)
        self.assertIn("Google Antigravity (agy -p)", out)
        self.assertEqual(Config.load(self.project).reviewer_backend, "antigravity")

        notes = models.set_model(self.project, False, models.PLANNER, NEON)
        self.assertIn(f"planner model: {NEON}", notes[0])
        self.assertTrue(any("applies when the next chat starts" in n for n in notes))
        self.assertFalse(any("/model" in n for n in notes))
        self.assertFalse(any("warning" in n for n in notes))
        self.assertEqual(Config.load(self.project).planner_backend, "antigravity")
        notes = models.set_model(self.project, False, models.PLANNER, "gemini-4-neon-high")
        self.assertFalse(any("warning" in n for n in notes))

        os.environ["AAAGENT_AGY_BIN"] = str(Path(self.tmp.name) / "missing")
        with mock.patch.object(backends.shutil, "which", return_value=None), \
                mock.patch.object(backends, "is_macos", return_value=False):
            notes = models.set_model(self.project, False, models.PLANNER, NEON)
        self.assertTrue(any("not found" in n for n in notes))
        with mock.patch.object(backends.shutil, "which", return_value=None), \
                mock.patch.object(backends, "is_macos", return_value=False):
            notes = models.backend_notes(Config.load(self.project), "worker1", NEON)
        self.assertTrue(any("not found" in n for n in notes))
        os.environ["AAAGENT_AGY_BIN"] = str(FAKE_AGY)
        cfg = Config.load(self.project)
        notes = models.backend_notes(cfg, "worker1", "antigravity/gemini-99-unknown")
        self.assertTrue(any("not in `agy models`" in n for n in notes))
        notes = models.backend_notes(cfg, "worker1", "gemini-4-neon-high")
        self.assertFalse(any("warning" in n for n in notes), "bare slug must be compared as a slug")

        empty = Path(self.tmp.name) / "empty_models.py"
        empty.write_text('#!/usr/bin/env python3\nimport sys\n'
                         'if sys.argv[1:] == ["models"]:\n    sys.exit(1)\n'
                         'sys.exit(0)\n')
        empty.chmod(0o755)
        os.environ["AAAGENT_AGY_BIN"] = str(empty)
        notes = models.backend_notes(Config.load(self.project), "worker1",
                                     "antigravity/gemini-99-unknown")
        self.assertFalse(any("not in `agy models`" in n for n in notes),
                         "an empty/failed `agy models` must not claim the name is wrong")
        os.environ["AAAGENT_AGY_BIN"] = str(FAKE_AGY)

    # -- 6. status and doctor -------------------------------------------------

    def test_status_marks_antigravity(self):
        self.config(f'[workers.worker1]\nmodel = "{NEON}"\n'
                    f'[reviewer]\nmodel = "{NEON_LOW}"\n')
        code, out = self.cli("status")
        self.assertEqual(code, 0, out)
        self.assertIn("[antigravity]", out)
        data = json.loads(self.cli("status", "--json")[1])
        self.assertEqual(data["workers"][0]["backend"], "antigravity")
        self.assertEqual(data["review"]["backend"], "antigravity")

    def doctor(self, *, agy=str(FAKE_AGY), sandbox_on=False, macos=False):
        calls: list[list[str]] = []
        paths = {"git": "/usr/bin/git", "opencode": str(FAKE_OC)}
        if agy:
            paths["agy"] = agy
        home = Path(self.tmp.name) / "home"
        agents = home / ".config" / "opencode" / "agents"
        agents.mkdir(parents=True, exist_ok=True)
        for name in ("aaagent-worker", "aaagent-committer", "aaagent-reviewer"):
            (agents / f"{name}.md").write_text("agent\n")

        def fake_run(argv, *args, **kwargs):
            argv = list(argv)
            calls.append(argv)
            code, stdout = 0, ""
            if agy and argv and argv[0] == agy:
                if argv[1:] == ["login", "--status"]:
                    code = 1 if os.environ.get("FAKE_AGY_LOGIN_FAIL") else 0
                elif argv[1:] == ["models"]:
                    stdout = ("gemini-4-neon-high Gemini Neon (High)\n"
                              "gemini-4-neon-low Gemini Neon (Low)\n")
            elif "auth" in argv and "list" in argv:
                stdout = "OpenCode Go\n"
            elif "models" in argv:
                stdout = ("opencode-go/deepseek-v4.1-flash\n"
                          "opencode-go/glm-5.3-flash\n")
            elif "--help" in argv:
                stdout = "Usage: opencode\n  --standalone\n  --session, -s\n  --prompt\n"
            elif "--version" in argv:
                stdout = "opencode v2.2.7"
            return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr="")

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": str(home)}), \
                mock.patch.object(cli.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(cli.shutil, "which", side_effect=lambda n: paths.get(n)), \
                mock.patch.object(cli.session, "find_claude", return_value=None), \
                mock.patch.object(cli.backends, "worker_claude", return_value=None), \
                mock.patch.object(cli.backends, "is_macos", return_value=False), \
                mock.patch.object(cli.sandbox, "is_macos", return_value=macos), \
                redirect_stdout(out):
            code = cli.cmd_doctor(None)
        return code, out.getvalue(), calls

    def test_doctor_checks_agy_login_and_model(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n'
                    f'[workers.worker1]\nmodel = "{NEON}"\n'
                    f'[reviewer]\nmodel = "{NEON_LOW}"\n'
                    f'[workers]\nsandbox = "on"\n')
        code, out, calls = self.doctor()
        self.assertEqual(code, 0, out)
        self.assertIn("Antigravity CLI (agy)", out)
        self.assertIn("agy logged in", out)
        self.assertIn(f"worker worker1: {NEON} (antigravity)", out)
        self.assertIn(f"reviewer: {NEON_LOW} (antigravity)", out)
        self.assertNotIn("bwrap (sandbox)", out)
        self.assertNotIn("socat (Claude Code sandbox)", out)
        self.assertEqual(sum(1 for c in calls if "login" in c), 1)
        self.assertEqual(sum(1 for c in calls if c == [str(FAKE_AGY), "models"]), 1)

    def test_doctor_antigravity_only_sandbox_needs_no_bwrap_or_socat(self):
        self.config(f'[orchestrator]\nmodel = "{NEON}"\n'
                    f'[workers.worker1]\nmodel = "{NEON}"\n'
                    f'[reviewer]\nmodel = "{NEON_LOW}"\n'
                    f'[workers]\nsandbox = "on"\n')
        for macos in (False, True):
            with self.subTest(macos=macos):
                code, out, _ = self.doctor(macos=macos)
                self.assertEqual(code, 0, out)
                self.assertNotIn("bwrap (sandbox)", out)
                self.assertNotIn("socat", out)
                self.assertNotIn("Claude Code sandbox", out)

    def test_doctor_fails_on_login_and_unknown_slug_and_missing_agy(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n'
                    f'[workers.worker1]\nmodel = "antigravity/gemini-99-unknown"\n')
        os.environ["FAKE_AGY_LOGIN_FAIL"] = "1"
        code, out, _ = self.doctor()
        self.assertEqual(code, 1, out)
        self.assertIn("run: agy login", out)
        self.assertIn("check `agy models`", out)
        os.environ.pop("FAKE_AGY_LOGIN_FAIL", None)
        with mock.patch.object(cli.backends, "find_agy", return_value=None):
            code, out, _ = self.doctor(agy=None)
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL  Antigravity CLI (agy)", out)

    def test_doctor_has_no_agy_line_when_unused(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        code, out, calls = self.doctor()
        self.assertEqual(code, 0, out)
        self.assertNotIn("agy", out)
        self.assertFalse(any("login" in c for c in calls))

    # -- 7. run_job and the full flow ----------------------------------------

    def test_run_job_on_antigravity_without_bwrap(self):
        cfg = Config.load(self.project)
        self.config('[workers]\nsandbox = "on"\n')
        job = self.job()
        with mock.patch.object(sandbox.shutil, "which", return_value=None):
            result = worker.run_job(self.project, job, cfg, out=io.StringIO())
        self.assertEqual(result["status"], "ok", result.get("error"))
        self.assertEqual(result["backend"], "antigravity")
        self.assertTrue(result["session"].startswith("agy:"))
        self.assertEqual(result["tokens"], {"input": 100, "output": 10})
        events = [json.loads(line) for line in Path(job["log"]).read_text().splitlines()]
        self.assertEqual(events[0]["event"], "init")
        self.assertEqual(result["session"], "agy:" + events[0]["conversation_id"])
        cmd = self.calls()[0]
        self.assertEqual(cmd[0], "-p")
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertTrue(settings["enableTerminalSandbox"])
        self.assertEqual(settings["toolPermission"], "proceed-in-sandbox")
        self.assertNotIn("command(*)", settings["permissions"]["allow"])

    def test_full_flow_on_antigravity(self):
        self.config(f'[git]\ndirect_commit = false\n'
                    f'[workers.worker1]\nmodel = "{NEON}"\n'
                    f'[reviewer]\nmodel = "{NEON_LOW}"\n')
        task = self.new_task()
        head0 = self.git("rev-parse", "HEAD").strip()
        code, out = self.run_dispatch(task)
        self.assertEqual(code, 0, out)
        self.assertTrue(task.report(1).is_file())
        self.assertEqual(task.load()["status"], "approved",
                         "the reviewer runs automatically after the implement round")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), head0)
        self.assertIn("gemini-4-neon-high", task.report(1).read_text())
        self.assertTrue(task.review(1).is_file())
        self.assertIn("gemini-4-neon-low", task.review(1).read_text())
        sessions = task.load()["sessions"]
        self.assertTrue(sessions["worker1"].startswith("agy:"))

        code, out = self.run_dispatch(task)
        self.assertEqual(code, 0, out)
        self.assertEqual(task.load()["status"], "committed")
        self.assertNotEqual(self.git("rev-parse", "HEAD").strip(), head0)
        calls = self.calls()
        self.assertEqual(len(calls), 3, calls)
        self.assertEqual([c[c.index("--model") + 1] for c in calls],
                         ["gemini-4-neon-high", "gemini-4-neon-low", "gemini-4-neon-high"])
        self.assertFalse(any("--conversation" in c for c in calls if "create one git commit" in c[2]),
                         "the commit job starts a fresh conversation")
        self.assertEqual(Path(self.oc_args_log).exists(), False, "opencode is never called")
        self.assertEqual(Path(self.claude_args_log).exists(), False, "claude is never called")

    def test_failed_antigravity_job_falls_back(self):
        self.config(f'[workers.worker1]\nmodel = "{NEON}"\n'
                    f'[workers.worker2]\nmodel = "{DS}"\n')
        os.environ["FAKE_AGY_FAIL"] = "gemini-4-neon-high"
        task = self.new_task()
        code, out = self.run_dispatch(task)
        self.assertEqual(code, 0, out)
        self.assertIn("retrying with worker2", out)
        self.assertEqual(task.load()["worker"], "worker2")
        self.assertEqual(task.load()["status"], "awaiting_review")


if __name__ == "__main__":
    unittest.main()
