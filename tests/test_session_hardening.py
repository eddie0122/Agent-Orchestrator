"""Hardening of the chat settings: the git deny list, the tmux session name, the exports.

The Claude planner chat denies the same history-changing git commands as the opencode chat;
two projects whose folders share a name get different tmux sessions; and the tmux panes
keep aaagent's configuration variables even when the tmux server was already running.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import session  # noqa: E402


class Case(unittest.TestCase):
    """A temp folder, and the caller's environment restored afterwards."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.env_backup = dict(os.environ)

        def restore():
            os.environ.clear()
            os.environ.update(self.env_backup)
        self.addCleanup(restore)
        os.environ["AAAGENT_USER_CONFIG"] = str(Path(self.tmp.name) / "none.toml")
        os.environ.update({
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        os.environ.pop("GIT_DIR", None)
        os.environ.pop("GIT_WORK_TREE", None)
        os.environ.pop("GIT_INDEX_FILE", None)

    def git(self, *args) -> str:
        return subprocess.run(["git", *args], cwd=self.project, check=True,
                              capture_output=True, text=True).stdout


class DenyListTest(Case):
    def test_the_claude_chat_denies_the_same_git_commands_as_opencode(self):
        self.git("init", "-q")
        deny = session.claude_settings(self.project)["permissions"]["deny"]
        for pattern in ("git checkout*", "git switch*", "git stash*", "git clean*",
                        "git rebase*"):
            self.assertIn(f"Bash({pattern})", deny)
        # The original history-changing commands are still denied.
        for pattern in ("git push*", "git commit*", "git reset*"):
            self.assertIn(f"Bash({pattern})", deny)


class TmuxSessionNameTest(Case):
    def test_two_projects_with_the_same_folder_name_get_different_sessions(self):
        first = Path(self.tmp.name) / "a" / "app"
        second = Path(self.tmp.name) / "b" / "app"
        first.mkdir(parents=True)
        second.mkdir(parents=True)

        name = session.tmux_session_name(first)
        self.assertNotEqual(name, session.tmux_session_name(second))
        self.assertTrue(name.startswith("aaagent-app-"))
        self.assertRegex(name, r"^[A-Za-z0-9_-]+$")

    def test_the_session_name_is_stable_for_the_same_path(self):
        self.assertEqual(session.tmux_session_name(self.project),
                         session.tmux_session_name(self.project))


class ExportsTest(Case):
    def test_exports_forward_the_configuration_variables(self):
        env = {"PATH": os.environ.get("PATH", ""),
               "AAAGENT_USER_CONFIG": "/x/y z.toml"}
        script = session._exports(self.project, env)
        self.assertIn("AAAGENT_USER_CONFIG='/x/y z.toml'", script)

    def test_exports_do_not_forward_marker_variables(self):
        env = {"PATH": os.environ.get("PATH", ""), "AAAGENT_DRIVER": "1"}
        script = session._exports(self.project, env)
        self.assertNotIn("AAAGENT_DRIVER", script)


if __name__ == "__main__":
    unittest.main()
