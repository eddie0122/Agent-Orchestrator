"""Only the chat pane tagged with this project's resolved path is ours.

`.aaagent/chat-pane` records a tmux pane id such as `%12`, and pane ids start over from `%0`
when the tmux server restarts: a stale file can point at another project's pane. These tests
cover the tag written when the chat starts and the check made before typing, killing or
respawning.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import attach, killer, session  # noqa: E402

TMUX = "/usr/bin/tmux"


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        (self.project / ".aaagent").mkdir()
        self.tag = str(self.project.resolve())
        self.env_backup = dict(os.environ)
        self.addCleanup(self.restore_env)
        os.environ["AAAGENT_USER_CONFIG"] = str(Path(self.tmp.name) / "none.toml")

    def restore_env(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    def pane_file(self, text="%9\n") -> None:
        (self.project / ".aaagent" / "chat-pane").write_text(text)


class OwnedChatPaneTest(Case):
    def owned(self, stdout: str, returncode: int = 0, which=TMUX):
        shown = mock.Mock(returncode=returncode, stdout=stdout, stderr="")
        with mock.patch.object(attach.shutil, "which", return_value=which), \
                mock.patch.object(attach.subprocess, "run", return_value=shown) as run:
            pane = attach.owned_chat_pane(self.project)
        return pane, run

    def test_returns_the_pane_when_its_tag_names_this_project(self):
        self.pane_file()
        pane, run = self.owned("%9\t" + self.tag + "\n")
        self.assertEqual(pane, "%9")
        self.assertEqual(run.call_args.args[0],
                         ["tmux", "display-message", "-p", "-t", "%9",
                          "#{pane_id}\t#{@aaagent_project}"])

    def test_a_tag_naming_another_path_is_not_ours(self):
        self.pane_file()
        pane, _ = self.owned("%9\t/elsewhere/proj\n")
        self.assertIsNone(pane)

    def test_an_empty_tag_is_not_ours(self):
        self.pane_file()
        pane, _ = self.owned("%9\t")
        self.assertIsNone(pane)

    def test_a_different_pane_id_is_not_ours(self):
        self.pane_file()
        pane, _ = self.owned("%8\t" + self.tag + "\n")
        self.assertIsNone(pane)

    def test_a_non_zero_tmux_exit_is_not_ours(self):
        self.pane_file()
        pane, _ = self.owned("%9\t" + self.tag + "\n", returncode=1)
        self.assertIsNone(pane)

    def test_a_missing_file_is_not_ours(self):
        self.pane_file()
        (self.project / ".aaagent" / "chat-pane").unlink()
        pane, run = self.owned("%9\t" + self.tag + "\n")
        self.assertIsNone(pane)
        run.assert_not_called()

    def test_without_tmux_nothing_is_ours(self):
        self.pane_file()
        pane, run = self.owned("%9\t" + self.tag + "\n", which=None)
        self.assertIsNone(pane)
        run.assert_not_called()

    def test_a_tmux_that_raises_is_not_ours(self):
        self.pane_file()
        with mock.patch.object(attach.shutil, "which", return_value=TMUX), \
                mock.patch.object(attach.subprocess, "run", side_effect=OSError("boom")):
            self.assertIsNone(attach.owned_chat_pane(self.project))


class TypeIntoChatTest(Case):
    def test_a_foreign_tag_receives_nothing(self):
        self.pane_file()
        foreign = mock.Mock(returncode=0, stdout="%9\t/elsewhere/proj\n", stderr="")
        with mock.patch.object(attach.shutil, "which", return_value=TMUX), \
                mock.patch.object(attach.subprocess, "run", return_value=foreign) as run:
            self.assertFalse(attach.type_into_chat(self.project, "@x "))
        self.assertEqual(len(run.call_args_list), 1, "nothing is typed into a foreign pane")


class ChatWindowTest(Case):
    def test_a_foreign_tag_has_no_window(self):
        self.pane_file()
        foreign = mock.Mock(returncode=0, stdout="%9\t/elsewhere/proj\n", stderr="")
        with mock.patch.object(killer.shutil, "which", return_value=TMUX), \
                mock.patch.object(killer.subprocess, "run", return_value=foreign) as run:
            self.assertIsNone(killer._chat_window(self.project))
        self.assertEqual(len(run.call_args_list), 1, "a foreign pane is not even asked for its window")

    def test_an_owned_pane_returns_its_window(self):
        self.pane_file()
        tag = mock.Mock(returncode=0, stdout="%9\t" + self.tag + "\n", stderr="")
        window = mock.Mock(returncode=0, stdout="@1\n", stderr="")
        with mock.patch.object(killer.shutil, "which", return_value=TMUX), \
                mock.patch.object(killer.subprocess, "run", side_effect=[tag, window]) as run:
            self.assertEqual(killer._chat_window(self.project), "@1")
        self.assertEqual(run.call_args_list[1].args[0],
                         ["tmux", "display-message", "-p", "-t", "%9", "#{window_id}"])


class TagChatPaneTest(Case):
    def test_it_sets_the_project_tag_on_the_pane(self):
        done = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(attach.subprocess, "run", return_value=done) as run:
            self.assertTrue(attach.tag_chat_pane("%9", self.project))
        self.assertEqual(run.call_args.args[0],
                         ["tmux", "set-option", "-p", "-t", "%9", "@aaagent_project", self.tag])
        self.assertEqual(run.call_args.kwargs["timeout"], 5)
        self.assertEqual(run.call_args.kwargs["stdin"], attach.subprocess.DEVNULL)

    def test_a_failed_tmux_call_is_false(self):
        done = mock.Mock(returncode=1, stdout="", stderr="no such pane")
        with mock.patch.object(attach.subprocess, "run", return_value=done):
            self.assertFalse(attach.tag_chat_pane("%9", self.project))

    def test_a_missing_tmux_is_false_and_does_not_raise(self):
        with mock.patch.object(attach.subprocess, "run", side_effect=OSError("no tmux")):
            self.assertFalse(attach.tag_chat_pane("%9", self.project))


class RestartPendingChatTest(Case):
    def test_a_foreign_pane_is_not_respawned(self):
        pending = self.project / ".aaagent" / "new-chat-pending.json"
        pending.write_text(json.dumps({"prompt": "go on"}) + "\n")
        with mock.patch.object(attach, "owned_chat_pane", return_value=None), \
                mock.patch.object(session, "respawn_chat") as respawn:
            self.assertFalse(session.restart_pending_chat(self.project, delay=0))
        respawn.assert_not_called()
        self.assertFalse(pending.exists(), "the marker is dropped, not left for later")


if __name__ == "__main__":
    unittest.main()
