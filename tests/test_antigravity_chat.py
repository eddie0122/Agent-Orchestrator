"""The orchestrator chat on Google Antigravity: command, agent, hooks, settings and sessions."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import backends, cli, compat, session, sessions  # noqa: E402
from aaagent.config import Config, project_config_path  # noqa: E402

FAKE_AGY = ROOT / "tests" / "fake_agy.py"
AGY_HOOK = ROOT / "claude" / "hooks" / "agy_chat.py"
NEON = "antigravity/gemini-4-neon-high"
CONV = "c3b6d4e5-1234-4567-89ab-0123456789ab"


class AntigravityChatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # A space in the project name checks quoting of the hook commands.
        self.project = Path(self.tmp.name) / "proj with space"
        self.project.mkdir()
        self.gemini = Path(self.tmp.name) / "gemini"
        self.args_log = Path(self.tmp.name) / "agy-args.jsonl"
        self.env_backup = dict(os.environ)
        os.environ.update({
            "AAAGENT_AGY_BIN": str(FAKE_AGY),
            "AAAGENT_GEMINI_DIR": str(self.gemini),
            "AAAGENT_OPENCODE_BIN": str(ROOT / "tests" / "fake_opencode.py"),
            "AAAGENT_USER_CONFIG": str(Path(self.tmp.name) / "none.toml"),
            "AAAGENT_PROJECT": str(self.project),
            "CLAUDE_CONFIG_DIR": str(Path(self.tmp.name) / "claude"),
            "FAKE_AGY_ARGS_LOG": str(self.args_log),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        (self.project / "README.md").write_text("hi\n")
        subprocess.run(["git", "add", "README.md"], cwd=self.project, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "commit", "-q", "-m", "init"], cwd=self.project, check=True)
        session.init_project(self.project, Config.load(self.project))
        self.use_antigravity()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    # -- helpers -------------------------------------------------------------

    def config(self, text: str) -> None:
        project_config_path(self.project).write_text(text)

    def use_antigravity(self, extra: str = "") -> None:
        self.config(f'[orchestrator]\nmodel = "{NEON}"\n{extra}')

    def cfg(self) -> Config:
        return Config.load(self.project)

    def chat_record(self) -> dict:
        return json.loads(session.chat_file(self.project).read_text())

    def hooks_json(self) -> dict:
        path = session.gemini_dir() / "config" / "agents" / session.antigravity_agent_name(
            self.project) / "hooks.json"
        return json.loads(path.read_text())

    def hook(self, event: str, payload, project: Path | None = None,
             env: dict | None = None, shell: bool = False) -> dict:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        run_env = dict(os.environ)
        if env:
            run_env.update(env)
        argv = [sys.executable, str(AGY_HOOK), event, str(project or self.project)]
        if shell:
            command = shlex.join(argv)
            proc = subprocess.run(["sh", "-c", command], input=text,
                                  capture_output=True, text=True, env=run_env)
        else:
            proc = subprocess.run(argv, input=text, capture_output=True, text=True, env=run_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    # -- the command ---------------------------------------------------------

    def test_chat_command_new_argv_and_settings(self):
        cfg = self.cfg()
        cmd = session.chat_command(self.project, cfg, None)
        self.assertEqual(cmd[0], str(FAKE_AGY))
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-neon-high")
        self.assertEqual(cmd[cmd.index("--agent") + 1], session.antigravity_agent_name(self.project))
        self.assertEqual(cmd[cmd.index("--mode") + 1], "accept-edits")
        self.assertEqual(json.loads(cmd[cmd.index("--settings") + 1]),
                         session.antigravity_chat_settings(self.project))
        self.assertNotIn("--effort", cmd)
        self.assertNotIn("--conversation", cmd)
        self.assertNotIn("-i", cmd)
        self.assertFalse(session.chat_file(self.project).exists(),
                         "a new chat's id is recorded by the hook, not before agy starts")
        agent_dir = session.gemini_dir() / "config" / "agents" / session.antigravity_agent_name(
            self.project)
        self.assertTrue((agent_dir / "agent.md").is_file())
        self.assertTrue((agent_dir / "hooks.json").is_file())

    def test_chat_command_resumed_effort_and_prompt(self):
        self.use_antigravity('thinking = "high"\nextra_args = ["--verbose"]\n')
        cfg = self.cfg()
        cmd = session.chat_command(self.project, cfg, "do the thing",
                                   resume_id="agy:" + CONV, model=NEON)
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        self.assertEqual(cmd[cmd.index("--conversation") + 1], CONV)
        self.assertEqual(cmd[-2:], ["-i", "do the thing"])
        self.assertNotIn("--verbose", cmd, "orchestrator extra_args stay Claude-only")
        record = self.chat_record()
        self.assertEqual(record["session_id"], "agy:" + CONV)
        self.assertEqual(record["backend"], "antigravity")
        self.assertIsNone(record["transcript_path"])
        self.assertIsNone(record["previous"])
        self.assertEqual(session.last_chat(self.project), "agy:" + CONV)

    def test_missing_agy_is_a_clear_error(self):
        os.environ["AAAGENT_AGY_BIN"] = str(Path(self.tmp.name) / "no-agy")
        with mock.patch.object(backends.shutil, "which", return_value=None), \
                mock.patch.object(backends, "is_macos", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "Antigravity CLI \\(agy\\) not found"):
                session.chat_command(self.project, self.cfg(), None)

    # -- agent.md and hooks.json ---------------------------------------------

    def test_agent_name_md_and_hooks(self):
        cfg = self.cfg()
        name = session.antigravity_agent_name(self.project)
        self.assertRegex(name, r"^aaagent-proj-with-space-[0-9a-f]{6}$")
        directory = session.write_antigravity_agent(self.project, cfg)
        self.assertEqual(directory.name, name)
        text = (directory / "agent.md").read_text()
        front, body = text.split("---\n", 2)[1], text.split("---\n", 2)[2]
        self.assertIn(f"name: {name}", front)
        self.assertIn("description: aaagent orchestrator", front)
        self.assertIn("mainAgent: true", front)
        self.assertIn("subagent: false", front)
        self.assertIn("hooks: [hooks.json]", front)
        self.assertIn("tools: [read_file, write_file, edit_file, run_command, search_web]", front)
        self.assertIn("aaagent: you are the orchestrator", body)
        self.assertIn("## Running on Antigravity", body)
        self.assertIn("aaagent dispatch <task> --timeout 100", body)
        self.assertIn("aaagent wait <task> --timeout 100", body)
        self.assertIn("only edit files inside .aaagent/", body)
        self.assertIn("ask the user plainly in your reply", body)
        for banned in ("/swarm", "/boost", "/teamwork", "subagents"):
            self.assertIn(banned, body)
        self.assertIn("open every mentioned image with your read tool", body)
        self.assertIn("aaagent fetch-local", body)
        self.assertIn("fetch-local -- '", body)

        hooks = self.hooks_json()
        entry = hooks["aaagent"]
        pre = entry["PreToolUse"][0]
        self.assertEqual(pre["matcher"], "write_file|edit_file|run_command")
        for tool in pre["matcher"].split("|"):
            self.assertIn(tool, session.ANTIGRAVITY_TOOLS)
        self.assertEqual(pre["hooks"][0]["timeout"], 10)
        for event in ("SessionStart", "PreInvocation", "Stop"):
            self.assertEqual(len(entry[event]), 1)
            self.assertEqual(entry[event][0]["type"], "command")
        guard_cmd = pre["hooks"][0]["command"]
        self.assertIn(str(AGY_HOOK), guard_cmd)
        self.assertIn("guard", guard_cmd)
        self.assertIn(shlex.quote(str(self.project)), guard_cmd)
        self.assertIn("record", entry["SessionStart"][0]["command"])
        self.assertIn("record", entry["PreInvocation"][0]["command"])
        self.assertIn("stop", entry["Stop"][0]["command"])

        # The quoted hook command must really work through `sh` with a space in the path.
        decision = self.hook("guard", {"toolCall": {"name": "run_command",
                                                    "args": {"CommandLine": "git status"}}},
                             shell=True)
        self.assertEqual(decision, {"decision": "allow"})

    def test_windows_hook_command_uses_list2cmdline(self):
        with mock.patch.object(compat, "is_windows", return_value=True):
            command = session._agy_hook_command("guard", self.project)
        self.assertEqual(command, subprocess.list2cmdline(
            [sys.executable, str(AGY_HOOK), "guard", str(self.project)]))
        self.assertIn(f'"{self.project}"', command)

    # -- settings ------------------------------------------------------------

    def test_settings_permissions(self):
        s = session.antigravity_chat_settings(self.project)
        allow, deny = s["permissions"]["allow"], s["permissions"]["deny"]
        self.assertFalse(s["enableTerminalSandbox"])
        self.assertIn("command(aaagent)", allow)
        for verb in ("status", "diff", "log", "show"):
            self.assertIn(f"command(git {verb})", allow)
        self.assertIn(f"read_file({self.project.resolve()})", allow)
        self.assertIn(f"write_file({(self.project / '.aaagent').resolve()})", allow)
        for verb in ("push", "commit", "reset", "rebase", "clean", "stash", "checkout", "switch"):
            self.assertIn(f"command(git {verb})", deny)
            regex = backends._antigravity_git_subcommand_regex(verb)
            self.assertIn(f"command(regex:{regex})", deny)
            self.assertRegex("git -C /x " + verb, regex)
        self.assertIn(f"write_file({(self.project / 'README.md').resolve()})", deny)
        self.assertNotIn(f"write_file({(self.project / '.aaagent').resolve()})", deny)
        self.assertNotIn(f"write_file({self.project.resolve()})", deny,
                         "never deny a parent of .aaagent")

    def test_settings_symlink_rules(self):
        # A self-referential symlink resolves to a folder containing .aaagent: denying the
        # resolved path (which wins over allow) would stop the planner from writing plans.
        (self.project / "self").symlink_to(".")
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "data.txt").write_text("x")
        (self.project / "out").symlink_to(outside)
        (self.project / "up").symlink_to("..")
        (self.project / "agent-link").symlink_to(".aaagent")
        (self.project / "tasks-link").symlink_to(".aaagent/tasks")
        deny = session.antigravity_chat_settings(self.project)["permissions"]["deny"]
        root = self.project.resolve()
        self.assertIn(f"write_file({root / 'self'})", deny)
        self.assertIn(f"write_file({root / 'out'})", deny)
        self.assertIn(f"write_file({outside.resolve()})", deny)
        # No second rule for .aaagent, the project root, inside .aaagent, or a parent.
        self.assertEqual(deny.count(f"write_file({root})"), 0)
        self.assertEqual(deny.count(f"write_file({root / '.aaagent'})"), 0)
        self.assertEqual(deny.count(f"write_file({(root / '.aaagent' / 'tasks').resolve()})"), 0)
        self.assertEqual(deny.count(f"write_file({root.parent})"), 0)

    def test_no_git_mode_denies_git_init(self):
        self.config('[git]\nbranch_mode = "none"\n' + project_config_path(self.project).read_text())
        s = session.antigravity_chat_settings(self.project)
        self.assertIn("command(git init)", s["permissions"]["deny"])
        self.assertIn("command(regex:" + backends._antigravity_git_subcommand_regex("init") + ")",
                      s["permissions"]["deny"])

    # -- recording through the real hook -------------------------------------

    def test_record_hook_writes_chat_json_and_sessions(self):
        first = {"hookEventName": "SessionStart", "conversationId": CONV,
                 "cwd": str(self.project), "lastUserInput": "first prompt"}
        self.assertEqual(self.hook("record", first), {})
        record = self.chat_record()
        self.assertEqual(record["session_id"], "agy:" + CONV)
        self.assertEqual(record["backend"], "antigravity")
        self.assertIsNone(record["transcript_path"])
        self.assertIsNone(record["previous"])
        data = sessions.load(self.project)
        self.assertEqual(data["current"], "agy:" + CONV)
        self.assertEqual(data["sessions"][0]["backend"], "antigravity")
        self.assertEqual(data["sessions"][0]["title"], "first prompt")

        # PreInvocation with invocationNum 0 also titles the chat, but does not replace it.
        self.assertEqual(self.hook("record", {"hookEventName": "PreInvocation",
                                              "invocationNum": 0, "conversationId": CONV,
                                              "lastUserInput": "second prompt"}), {})
        self.assertEqual(self.chat_record(), record, "recording the same id again is a no-op")
        self.assertEqual(sessions.load(self.project)["sessions"][0]["title"], "first prompt")
        self.assertEqual(self.hook("record", {"hookEventName": "PreInvocation",
                                              "invocationNum": 1, "conversationId": CONV,
                                              "lastUserInput": "third prompt"}), {})
        self.assertEqual(sessions.load(self.project)["sessions"][0]["title"], "first prompt")

        # Subagent conversations are ignored.
        self.hook("record", {"hookEventName": "SessionStart", "conversationId": "sub-conv",
                             "rootConversationId": CONV, "lastUserInput": "subagent job"})
        self.assertEqual(self.chat_record()["session_id"], "agy:" + CONV)
        self.assertEqual(len(sessions.load(self.project)["sessions"]), 1)

    def test_previous_chat_and_same_id_recording(self):
        self.hook("record", {"hookEventName": "SessionStart", "conversationId": CONV})
        other = "99999999-aaaa-bbbb-cccc-dddddddddddd"
        self.hook("record", {"hookEventName": "SessionStart", "conversationId": other})
        record = self.chat_record()
        self.assertEqual(record["session_id"], "agy:" + other)
        self.assertEqual(record["previous"]["session_id"], "agy:" + CONV)
        self.assertEqual(record["previous"]["backend"], "antigravity")
        self.assertEqual(session.last_chat(self.project), "agy:" + other)

        # Running SessionStart and PreInvocation for the same id must not move it to previous.
        self.hook("record", {"hookEventName": "SessionStart", "conversationId": other})
        self.hook("record", {"hookEventName": "PreInvocation", "invocationNum": 0,
                             "conversationId": other})
        self.assertEqual(self.chat_record()["previous"]["session_id"], "agy:" + CONV)

        # Resuming an older id through chat_command also keeps the history straight.
        cmd = session.chat_command(self.project, self.cfg(), None, resume_id="agy:" + CONV)
        self.assertEqual(cmd[cmd.index("--conversation") + 1], CONV)
        self.assertEqual(self.chat_record()["session_id"], "agy:" + CONV)
        self.assertEqual(self.chat_record()["previous"]["session_id"], "agy:" + other)

    # -- the guard -----------------------------------------------------------

    def test_guard_edit_decisions(self):
        aaagent = self.project / ".aaagent" / "plan.md"
        self.assertEqual(self.hook("guard", {"toolCall": {"name": "write_file", "args": {
            "Path": str(aaagent)}}}), {"decision": "allow"})
        self.assertEqual(self.hook("guard", {"cwd": str(self.project), "toolCall": {
            "name": "edit_file", "args": {"Path": ".aaagent/plan.md"}}}),
            {"decision": "allow"})
        artifact = Path(self.tmp.name) / "artifacts"
        self.assertEqual(self.hook("guard", {"artifactDirectoryPath": str(artifact),
                                             "toolCall": {"name": "write_file", "args": {
                                                 "Path": str(artifact / "shot.png")}}}),
                         {"decision": "allow"})
        # On macOS /tmp and /var are symlinks: both sides must be resolved before comparing.
        self.assertEqual(self.hook("guard", {"toolCall": {"name": "write_file", "args": {
            "Path": str(self.project / ".aaagent" / "plan.md")}}}),
            {"decision": "allow"})

        denied = self.hook("guard", {"toolCall": {"name": "write_file", "args": {
            "Path": str(self.project / "src" / "app.py")}}})
        self.assertEqual(denied["decision"], "deny")
        self.assertIn("you are the planner and reviewer", denied["reason"])
        self.assertIn("aaagent new", denied["reason"])
        self.assertIn("worker will implement it", denied["reason"])

        denied = self.hook("guard", {"toolCall": {"name": "edit_file", "args": {
            "Path": str(self.project / ".aaagent-evil" / "x")}}})
        self.assertEqual(denied["decision"], "deny")

    def test_guard_broken_input_fails_closed(self):
        for text in ("not json", "[]", "{}"):
            decision = self.hook("guard", text)
            self.assertEqual(decision["decision"], "deny", text)
            self.assertIn("guard failed", decision["reason"], text)
        for call in (None, [], "run_command", 42, {"name": "run_command"}):
            decision = self.hook("guard", {"toolCall": call})
            self.assertEqual(decision["decision"], "deny", repr(call))
            self.assertIn("guard failed", decision["reason"])
        for args in ({}, {"Path": ""}, None):
            decision = self.hook("guard", {"toolCall": {"name": "write_file", "args": args}})
            self.assertEqual(decision["decision"], "deny")
            self.assertIn("guard failed", decision["reason"])
        self.assertEqual(self.hook("guard", {"toolCall": {"name": "run_command", "args": {}}})
                         ["decision"], "deny")

    def test_guard_command_decisions(self):
        def decision(line: str, config: str | None = None):
            if config:
                self.config(config)
            return self.hook("guard", {"toolCall": {"name": "run_command",
                                                    "args": {"CommandLine": line}}})

        for line in ("git push", "git push origin main", "git -C /x push",
                     "git --no-pager reset --hard", "git status && git commit -m x",
                     'git commit -m "fix: reset the form"', "cd /x; git rebase main",
                     "echo hi | git stash", "(git checkout main)",
                     "git status\ngit clean -fd", "$(git switch main)",
                     "FOO=1 git push", "A=1 B=2 git commit -m x",
                     "/usr/bin/git push", "C:\\git\\git.exe push", "git.exe reset --hard",
                     "env A=1 git push", "env A=1 command git push",
                     "command git push", "exec git push", "nohup git push",
                     "time git push", "sudo git push", "then git push",
                     "do git push", "else git push", "{ git push", "! git push",
                     "if true; then git stash; fi", "git status && then git push",
                     "env FOO=1 command /usr/bin/git.exe reset --hard"):
            self.assertEqual(decision(line)["decision"], "deny", line)
        for line in ("git status", "git diff --stat", "git log --grep push",
                     'echo "git push"', "aaagent dispatch 001-x --timeout 100",
                     "aaagent wait 001-x --timeout 100",
                     "FOO=1 git status", "/usr/bin/git log --grep push",
                     'echo "then git push"', "env A=1 git diff"):
            self.assertEqual(decision(line)["decision"], "allow", line)
        self.assertEqual(decision("git init")["decision"], "allow")
        no_git = '[git]\nbranch_mode = "none"\n' + project_config_path(self.project).read_text()
        self.assertEqual(decision("git init", no_git)["decision"], "deny")

    # -- stop, sessions, launch ----------------------------------------------

    def test_stop_hook_calls_chat_stop_when_idle(self):
        pending = self.project / ".aaagent" / "new-chat-pending.json"
        pending.write_text(json.dumps({"prompt": "continue"}))
        self.assertEqual(self.hook("stop", {"fullyIdle": False}), {})
        self.assertTrue(pending.is_file(), "a still-busy turn must not restart the chat")
        self.assertEqual(self.hook("stop", {"fullyIdle": True}), {})
        self.assertFalse(pending.is_file(), "chat_stop.py handles the pending new chat")
        self.assertEqual(self.hook("stop", {}), {})  # missing fullyIdle is not false

    def test_sessions_list_lookup_and_delete(self):
        self.hook("record", {"hookEventName": "SessionStart", "conversationId": CONV,
                             "lastUserInput": "build the thing"})
        listed = sessions.list_sessions(self.project)
        self.assertEqual(len(listed), 1)
        entry = listed[0]
        self.assertEqual(entry["id"], "agy:" + CONV)
        self.assertEqual(entry["short"], CONV[:8])
        self.assertEqual(entry["backend"], "antigravity")
        self.assertEqual(entry["title"], "build the thing")
        self.assertTrue(entry["available"])
        for ref in (CONV[:8], "agy:" + CONV[:8], "agy:" + CONV):
            self.assertEqual(sessions.lookup(self.project, ref)["id"], "agy:" + CONV, ref)
        self.assertEqual(sessions.find(self.project, CONV[:8])["id"], "agy:" + CONV)
        removed = sessions.delete(self.project, CONV[:8], force=True)
        self.assertFalse(removed["conversation_deleted"])
        self.assertEqual(sessions.list_sessions(self.project), [])

    def test_launch_opens_fake_agy(self):
        code = session.launch(self.project, use_tmux=False, manage_workers=False)
        self.assertEqual(code, 0)
        calls = [json.loads(line) for line in self.args_log.read_text().splitlines()]
        self.assertEqual(len(calls), 1)
        argv = [str(FAKE_AGY), *calls[0]]
        self.assertEqual(argv[argv.index("--agent") + 1],
                         session.antigravity_agent_name(self.project))
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]),
                         session.antigravity_chat_settings(self.project))

    def test_doctor_checks_the_antigravity_planner_without_claude(self):
        calls: list[list[str]] = []

        def fake_run(argv, *args, **kwargs):
            argv = list(argv)
            calls.append(argv)
            stdout = ""
            if argv[:1] == [str(FAKE_AGY)]:
                if argv[1:] == ["login", "--status"]:
                    return subprocess.CompletedProcess(argv, 0, "", "")
                if argv[1:] == ["models"]:
                    stdout = "gemini-4-neon-high Gemini Neon (High)\n"
            elif "auth" in argv and "list" in argv:
                stdout = "OpenCode Go\n"
            elif "models" in argv:
                stdout = ("opencode-go/deepseek-v4.1-flash\n"
                          "opencode-go/glm-5.3-flash\n")
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        cwd = Path.cwd()
        home = Path(self.tmp.name) / "home"
        agents = home / ".config" / "opencode" / "agents"
        agents.mkdir(parents=True)
        for name in ("aaagent-worker", "aaagent-committer", "aaagent-reviewer"):
            (agents / f"{name}.md").write_text("agent\n")
        os.chdir(self.project)
        try:
            with mock.patch.dict(os.environ, {"HOME": str(home)}), \
                    mock.patch.object(cli.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(cli.shutil, "which", side_effect=lambda n:
                                      "/usr/bin/git" if n == "git" else (
                                          str(ROOT / "tests" / "fake_opencode.py")
                                          if n == "opencode" else None)), \
                    mock.patch.object(cli.session, "find_claude", return_value=None), \
                    mock.patch.object(cli.backends, "worker_claude", return_value=None), \
                    mock.patch.object(cli.backends, "is_macos", return_value=False), \
                    redirect_stdout(out):
                code = cli.cmd_doctor(None)
        finally:
            os.chdir(cwd)
        text = out.getvalue()
        self.assertEqual(code, 0, text)
        self.assertIn(f"planner: {NEON} (antigravity)", text)
        self.assertIn("agy logged in", text)
        self.assertIn("claude CLI (not found)", text)
        self.assertTrue(any("claude CLI (not found)" in line and line.strip().startswith("warn")
                            for line in text.splitlines()), text)
        self.assertIn("all good.", text)
        self.assertEqual(sum(1 for c in calls if "login" in c), 1)


if __name__ == "__main__":
    unittest.main()
