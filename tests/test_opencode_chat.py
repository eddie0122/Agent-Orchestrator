"""The orchestrator chat on opencode: the command, its config, sessions and model choices."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import cli, models, session, sessions  # noqa: E402
from aaagent.config import PLANNER_CHOICES, Config, project_config_path  # noqa: E402

FAKE_OC = ROOT / "tests" / "fake_opencode.py"
DS = "opencode-go/deepseek-v4.1-flash"
CLAUDE_ID = "0f9c2f7e-7a4b-4c2d-9d21-1a2b3c4d5e6f"


class OpenCodeChatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.agent = self.project / ".aaagent"
        self.agent.mkdir()
        self.env_backup = dict(os.environ)
        os.environ.update({
            "AAAGENT_OPENCODE_BIN": str(FAKE_OC),
            "AAAGENT_AGY_BIN": str(Path(self.tmp.name) / "no-agy"),  # never a real agy
            "AAAGENT_USER_CONFIG": str(Path(self.tmp.name) / "none.toml"),
            "AAAGENT_PROJECT": str(self.project),
            "CLAUDE_CONFIG_DIR": str(Path(self.tmp.name) / "claude"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        session.init_project(self.project, Config.load(self.project))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def config(self, text: str) -> None:
        project_config_path(self.project).write_text(text)

    def use_opencode(self) -> None:
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')

    def chat_record(self) -> dict:
        return json.loads(session.chat_file(self.project).read_text())

    def agent_file(self) -> Path:
        return session.opencode_chat_dir(self.project) / "agents" / "aaagent-orchestrator.md"

    # -- the command ---------------------------------------------------------

    def test_opencode_chat_command_argv_and_config(self):
        self.use_opencode()
        cfg = Config.load(self.project)
        cmd = session.chat_command(self.project, cfg, None, resume_id="ses_aaagent_test")
        config_dir = self.project / ".aaagent" / "opencode-chat"
        self.assertEqual(cmd, [
            "env", f"PWD={self.project}", f"OPENCODE_CONFIG_DIR={config_dir}",
            f'OPENCODE_CONFIG_CONTENT={{"default_agent":"aaagent-orchestrator","model":"{DS}"}}',
            str(FAKE_OC), "--standalone", "-s", "ses_aaagent_test", str(self.project),
        ])
        config = json.loads((config_dir / "opencode.json").read_text())
        self.assertEqual(config, {"default_agent": "aaagent-orchestrator", "model": DS})
        content = next(arg for arg in cmd if arg.startswith("OPENCODE_CONFIG_CONTENT="))
        self.assertEqual(json.loads(content.split("=", 1)[1]), config,
                         "the env override and opencode.json must not drift")
        self.assertTrue((config_dir / "agents" / "aaagent-orchestrator.md").is_file())

        cmd = session.chat_command(self.project, cfg, "do the thing",
                                   resume_id="ses_aaagent_test")
        self.assertEqual(cmd[cmd.index("--prompt") + 1], "do the thing")
        self.assertEqual(cmd[-1], str(self.project))

    def test_a_new_opencode_session_id_is_minted_and_recorded(self):
        self.use_opencode()
        cfg = Config.load(self.project)
        cmd = session.chat_command(self.project, cfg, None)
        session_id = cmd[cmd.index("-s") + 1]
        self.assertRegex(session_id, r"^ses_aaagent\d{14}_[0-9a-f]{6}$")

        record = self.chat_record()
        self.assertEqual(record["session_id"], session_id)
        self.assertEqual(record["backend"], "opencode")
        self.assertIsNone(record["transcript_path"])
        self.assertIsNone(record["previous"])

        data = sessions.load(self.project)
        self.assertEqual(data["current"], session_id)
        self.assertEqual(data["sessions"][0]["backend"], "opencode")
        self.assertEqual(session.last_chat(self.project), session_id,
                         "an opencode chat is usable without a transcript")

        again = session.chat_command(self.project, cfg, None, resume_id=session_id)
        self.assertEqual(again[again.index("-s") + 1], session_id, "resume reuses the id")

    def test_the_previous_opencode_chat_is_kept(self):
        self.use_opencode()
        cfg = Config.load(self.project)
        first = session.chat_command(self.project, cfg, None)
        first_id = first[first.index("-s") + 1]
        second = session.chat_command(self.project, cfg, None)
        second_id = second[second.index("-s") + 1]
        self.assertNotEqual(first_id, second_id)

        record = self.chat_record()
        self.assertEqual(record["session_id"], second_id)
        self.assertEqual(record["previous"]["session_id"], first_id)
        self.assertEqual(record["previous"]["backend"], "opencode")
        self.assertEqual(session.previous_chat(self.project), first_id)

    def test_opencode_not_found_is_a_clear_error(self):
        self.use_opencode()
        missing = str(Path(self.tmp.name) / "no-opencode")
        with mock.patch.dict(os.environ, {"AAAGENT_OPENCODE_BIN": missing}):
            cfg = Config.load(self.project)
            with self.assertRaisesRegex(RuntimeError, "opencode not found"):
                session.chat_command(self.project, cfg, None)

    # -- the agent file ------------------------------------------------------

    def test_opencode_json_and_agent_file(self):
        self.use_opencode()
        cfg = Config.load(self.project)
        directory = session.write_opencode_chat_config(self.project, cfg)
        self.assertEqual(directory, self.project / ".aaagent" / "opencode-chat")
        self.assertEqual(json.loads((directory / "opencode.json").read_text()),
                         {"default_agent": "aaagent-orchestrator", "model": DS})

        text = self.agent_file().read_text()
        self.assertTrue(text.startswith("---\n"))
        self.assertIn("description: aaagent orchestrator", text)
        self.assertIn("mode: primary", text)
        self.assertIn("permissions:", text)
        self.assertIn('resource: ".aaagent/*"', text)
        self.assertIn('resource: "*/.aaagent/*"', text)
        self.assertNotIn(f'resource: "{self.project.resolve()}', text,
                         "edit rules match project-relative paths, not absolute ones")
        self.assertIn("action: shell", text)
        self.assertNotIn("action: bash", text)
        for pattern in ("git commit *", "git * commit *", "git push *", "git * push *",
                        "git reset *", "git rebase *", "git clean *", "git stash *",
                        "git checkout *", "git switch *"):
            self.assertIn(f'resource: "{pattern}"', text)
        self.assertNotIn("git init *", text, "a real repository may be initialised")
        self.assertIn("aaagent: you are the orchestrator", text)
        self.assertIn("## Running on opencode", text)
        self.assertIn("open every mentioned image with your read tool", text)
        self.assertIn("aaagent fetch-local", text)
        self.assertIn("fetch-local -- '", text)
        self.assertNotIn('fetch-local "<the user\'s message>"', text)
        self.assertNotIn("Image attachments are not available", text)

    def test_the_git_rules_the_worker_denies_are_denied_here_too(self):
        self.use_opencode()
        cfg = Config.load(self.project)
        text = session.opencode_agent_text(cfg, self.project)
        for pattern in ("git rebase *", "git clean *", "git stash *",
                        "git checkout *", "git switch *"):
            self.assertIn(f'  - action: shell\n    resource: "{pattern}"\n    effect: deny', text)

    def test_the_claude_chat_deny_list_matches_the_opencode_chat(self):
        deny = session.claude_settings(self.project)["permissions"]["deny"]
        self.assertEqual(deny, ["Bash(git push*)", "Bash(git commit*)", "Bash(git reset*)",
                                "Bash(git rebase*)", "Bash(git clean*)", "Bash(git stash*)",
                                "Bash(git checkout*)", "Bash(git switch*)"])

    def test_aaagent_edit_allows_come_after_the_deny(self):
        self.use_opencode()
        cfg = Config.load(self.project)
        text = session.opencode_agent_text(cfg, self.project)
        deny = text.index('  - action: edit\n    resource: "*"\n    effect: deny')
        allow_relative = text.index('  - action: edit\n    resource: ".aaagent/*"\n    effect: allow')
        allow_nested = text.index(
            '  - action: edit\n    resource: "*/.aaagent/*"\n    effect: allow')
        self.assertLess(deny, allow_relative, "the deny must not override the allow")
        self.assertLess(allow_relative, allow_nested)

    def test_no_git_denies_git_init_and_adds_the_no_git_prompt(self):
        self.config(f'[git]\nbranch_mode = "none"\n[orchestrator]\nmodel = "{DS}"\n')
        cfg = Config.load(self.project)
        text = session.opencode_agent_text(cfg, self.project)
        self.assertIn("action: shell", text)
        self.assertIn('resource: "git init *"', text)
        self.assertIn("## This project runs without git", text)

    def test_the_config_model_can_be_overridden_for_one_chat(self):
        self.use_opencode()
        cfg = Config.load(self.project)
        session.write_opencode_chat_config(self.project, cfg, model="opencode-go/kimi-k3")
        data = json.loads((session.opencode_chat_dir(self.project) / "opencode.json").read_text())
        self.assertEqual(data["model"], "opencode-go/kimi-k3")

    def test_fetch_local_takes_single_quoted_paths_after_the_double_dash(self):
        env = {k: v for k, v in os.environ.items() if k != "AAAGENT_VSCODE"}
        with mock.patch.dict(os.environ, env, clear=True):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli.main(["fetch-local", "--", "/Users/me/x.png"])
        self.assertEqual(code, 0)
        self.assertIn("/Users/me/x.png", buf.getvalue())

    # -- cross-backend resume ------------------------------------------------

    def test_a_claude_chat_is_not_resumed_on_opencode(self):
        transcript = Path(self.tmp.name) / "claude.jsonl"
        transcript.write_text("{}\n")
        session.chat_file(self.project).write_text(json.dumps({
            "session_id": CLAUDE_ID, "transcript_path": str(transcript),
            "at": "2026-12-04T10:00:00+0900", "previous": None,
        }))
        self.use_opencode()
        self.assertIsNone(session.last_chat(self.project))
        self.assertIsNone(session.previous_chat(self.project))
        self.assertEqual(session.last_chat(self.project, "claude"), CLAUDE_ID,
                         "the Claude entry is still valid for a Claude chat")

    def test_an_opencode_chat_is_not_resumed_on_claude(self):
        session.chat_file(self.project).write_text(json.dumps({
            "session_id": "ses_aaagent20261204100000_abcdef",
            "transcript_path": None, "backend": "opencode",
            "at": "2026-12-04T10:00:00+0900", "previous": None,
        }))
        self.config("")
        self.assertIsNone(session.last_chat(self.project))
        self.assertIsNone(session.previous_chat(self.project))
        self.assertEqual(session.last_chat(self.project, "opencode"),
                         "ses_aaagent20261204100000_abcdef")

    def test_chat_command_drops_a_session_id_from_the_other_backend(self):
        self.use_opencode()
        cfg = Config.load(self.project)
        cmd = session.chat_command(self.project, cfg, None, resume_id=CLAUDE_ID)
        session_id = cmd[cmd.index("-s") + 1]
        self.assertNotEqual(session_id, CLAUDE_ID)
        self.assertTrue(session_id.startswith("ses_aaagent"))

    # -- the Claude path is unchanged ---------------------------------------

    def test_planner_opus_uses_the_claude_command(self):
        cfg = Config.load(self.project)
        with mock.patch.object(session, "find_claude", return_value="/bin/claude"):
            expected = session.claude_command(self.project, cfg, "/bin/claude", None)
            self.assertEqual(session.chat_command(self.project, cfg, None), expected)
            expected = session.claude_command(self.project, cfg, "/bin/claude", "hi",
                                              CLAUDE_ID, None)
            self.assertEqual(session.chat_command(self.project, cfg, "hi", CLAUDE_ID), expected)

    # -- launch --------------------------------------------------------------

    def test_launch_opens_opencode_with_the_project_as_pwd(self):
        self.use_opencode()
        with mock.patch.object(session.subprocess, "call", return_value=0) as call:
            code = session.launch(self.project, use_tmux=False, manage_workers=False)
        self.assertEqual(code, 0)
        argv = call.call_args.args[0]
        self.assertEqual(argv[0], "env")
        resolved = str(self.project.resolve())
        self.assertIn(f"PWD={resolved}", argv)
        self.assertIn("--standalone", argv)
        self.assertEqual(argv[-1], resolved)
        self.assertTrue((self.project / ".aaagent" / "opencode-chat" / "opencode.json").is_file())

    # -- sessions.json -------------------------------------------------------

    def test_opencode_sessions_are_listed_and_deleted_without_a_transcript(self):
        sessions.record_start(self.project, "ses_aaagent_abc", None, backend="opencode")
        entry = sessions.load(self.project)["sessions"][0]
        self.assertEqual(entry["backend"], "opencode")

        shown = sessions.list_sessions(self.project)[0]
        self.assertEqual(shown["backend"], "opencode")
        self.assertTrue(shown["available"], "no transcript is not gone for opencode")
        self.assertEqual(sessions.delete_gone(self.project), [])

        removed = sessions.delete(self.project, "ses_aaagent_abc", force=True)
        self.assertFalse(removed["conversation_deleted"])
        self.assertEqual(sessions.list_sessions(self.project), [])

    # -- `aaagent model` -----------------------------------------------------

    def test_planner_choices_include_opencode_models_for_an_opencode_planner(self):
        self.use_opencode()
        cfg = Config.load(self.project)
        names = models.choices(cfg, models.PLANNER)
        self.assertIn(DS, names)
        self.assertIn("opus", names)

    def test_planner_choices_for_a_claude_planner_start_with_the_claude_list(self):
        cfg = Config.load(self.project)
        names = models.choices(cfg, models.PLANNER)
        self.assertEqual(names[:len(PLANNER_CHOICES)], PLANNER_CHOICES)
        self.assertIn(DS, names, "opencode models are offered whatever the planner backend")

    def test_setting_an_opencode_planner_says_it_applies_to_the_next_chat(self):
        self.use_opencode()
        notes = models.set_model(self.project, True, models.PLANNER, DS)
        self.assertTrue(any("applies when the next chat starts" in note for note in notes))
        self.assertFalse(any("/model" in note for note in notes))

        notes = models.set_model(self.project, True, models.PLANNER, "sonnet")
        self.assertTrue(any("/model sonnet" in note for note in notes),
                        "Claude models still get the /model advice")


if __name__ == "__main__":
    unittest.main()
