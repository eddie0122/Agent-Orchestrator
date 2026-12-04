"""`aaagent.chat_idle`: restart an opencode chat once its reply has finished.

opencode has no Stop hook, so `aaagent pr` (branch_mode = pr-auto) starts this watcher
detached. It polls `opencode session export` until the last message is an idle event newer
than the moment the watcher started, then runs `chat_stop.py` unchanged.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import branching, chat_idle  # noqa: E402


def export(*messages):
    return {"info": {"id": "ses_x"}, "messages": list(messages)}


def idle(created):
    return {"type": "idle", "time": {"created": created}, "outcome": "succeeded"}


def user(created):
    return {"type": "user", "time": {"created": created}}


def result(payload, returncode=0):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(returncode=returncode, stdout=text, stderr="")


class IsIdleAfterTest(unittest.TestCase):
    def test_an_idle_message_after_the_start_is_idle(self):
        self.assertTrue(chat_idle.is_idle_after(export(user(1), idle(2000)), 1000))

    def test_an_idle_message_exactly_at_the_start_is_idle(self):
        self.assertTrue(chat_idle.is_idle_after(export(idle(1000)), 1000))

    def test_an_idle_message_before_the_start_is_not_idle(self):
        self.assertFalse(chat_idle.is_idle_after(export(idle(999)), 1000))

    def test_a_last_message_of_another_type_is_not_idle(self):
        self.assertFalse(chat_idle.is_idle_after(export(idle(2000), user(3000)), 1000))

    def test_no_messages_is_not_idle(self):
        self.assertFalse(chat_idle.is_idle_after(export(), 1000))

    def test_malformed_exports_are_not_idle(self):
        for bad in ({}, None, [], {"messages": None}, {"messages": [None]},
                    {"messages": [{"type": "idle"}]},
                    {"messages": [{"type": "idle", "time": 5}]}):
            with self.subTest(bad=bad):
                self.assertFalse(chat_idle.is_idle_after(bad, 1000))


class ChatRunningTest(unittest.TestCase):
    def ps(self, lines, returncode=0):
        return SimpleNamespace(returncode=returncode, stdout="\n".join(lines) + "\n", stderr="")

    def test_a_running_chat_is_found(self):
        run = mock.Mock(return_value=self.ps([
            "python -m aaagent.chat_idle /p SID 1",
            "opencode --standalone -s SID /p",
        ]))
        self.assertTrue(chat_idle.chat_running("SID", "opencode", run=run))
        self.assertEqual(run.call_args.args[0], ["ps", "-eo", "args="])
        self.assertEqual(run.call_args.kwargs["timeout"], 10)
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_the_watcher_and_an_export_do_not_count(self):
        run = mock.Mock(return_value=self.ps([
            "python -m aaagent.chat_idle /p SID 1",
            "opencode session export SID --standalone",
        ]))
        self.assertFalse(chat_idle.chat_running("SID", "opencode", run=run))

    def test_an_absolute_opencode_binary_with_the_long_session_flag_is_found(self):
        run = mock.Mock(return_value=self.ps([
            "/home/u/.opencode/bin/opencode --standalone --session SID /p",
        ]))
        self.assertTrue(chat_idle.chat_running("SID", "opencode", run=run))

    def test_a_failed_or_raising_ps_is_unknown(self):
        for run in (mock.Mock(return_value=self.ps([], returncode=1)),
                    mock.Mock(side_effect=OSError("no ps"))):
            with self.subTest(run=run):
                self.assertIsNone(chat_idle.chat_running("SID", "opencode", run=run))


class WaitUntilIdleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()

    def test_it_polls_until_the_chat_is_idle(self):
        run = mock.Mock(side_effect=[
            result(export(user(3000))),
            result(export(user(3000))),
            result(export(user(3000), idle(3000))),
        ])
        sleep = mock.Mock()
        self.assertTrue(chat_idle.wait_until_idle(
            self.project, "ses_aaagent1", 2000, "opencode", sleep=sleep, run=run))
        self.assertEqual(run.call_count, 3)
        self.assertEqual(sleep.call_count, 2, "no sleep after the idle run")
        command = run.call_args.args[0]
        self.assertEqual(command, ["opencode", "session", "export", "ses_aaagent1",
                                   "--standalone"])
        self.assertEqual(run.call_args.kwargs["cwd"], self.project)
        self.assertEqual(run.call_args.kwargs["env"]["PWD"], str(self.project))
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["timeout"], 30)

    def test_it_gives_up_after_the_limit(self):
        run = mock.Mock(return_value=result(export(user(3000))))
        started = time.monotonic()
        self.assertFalse(chat_idle.wait_until_idle(
            self.project, "ses_aaagent1", 2000, "opencode", poll=0.01, limit=0.05, run=run))
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertGreater(run.call_count, 1)

    def test_a_timed_out_export_is_ignored(self):
        run = mock.Mock(side_effect=[
            subprocess.TimeoutExpired("opencode", 30),
            result(export(idle(3000))),
        ])
        self.assertTrue(chat_idle.wait_until_idle(
            self.project, "ses_aaagent1", 2000, "opencode", sleep=mock.Mock(), run=run))
        self.assertEqual(run.call_count, 2)

    def test_failed_runs_and_broken_json_are_ignored(self):
        run = mock.Mock(side_effect=[
            result("", returncode=1),
            result("{not json"),
            result(export(idle(3000))),
        ])
        self.assertTrue(chat_idle.wait_until_idle(
            self.project, "ses_aaagent1", 2000, "opencode", sleep=mock.Mock(), run=run))
        self.assertEqual(run.call_count, 3)

    def test_two_gone_results_stop_the_wait(self):
        alive = mock.Mock(return_value=False)
        run = mock.Mock(return_value=result(export(user(3000))))
        status = {}
        self.assertFalse(chat_idle.wait_until_idle(
            self.project, "ses_aaagent1", 2000, "opencode", sleep=mock.Mock(), run=run,
            alive=alive, status=status))
        self.assertLessEqual(run.call_count, 2)
        self.assertEqual(alive.call_count, 2)
        self.assertEqual(status["reason"], "gone")

    def test_an_unknown_chat_state_keeps_waiting_until_idle(self):
        alive = mock.Mock(return_value=None)
        run = mock.Mock(side_effect=[
            result(export(user(3000))),
            result(export(idle(3000))),
        ])
        self.assertTrue(chat_idle.wait_until_idle(
            self.project, "ses_aaagent1", 2000, "opencode", sleep=mock.Mock(), run=run,
            alive=alive))
        self.assertEqual(alive.call_count, 2)
        self.assertEqual(run.call_count, 2)


class MainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        (self.project / ".aaagent").mkdir(parents=True)
        self.pending = self.project / ".aaagent" / "new-chat-pending.json"
        self.log = self.project / ".aaagent" / "workers" / "chat-restart.log"

    def run_main(self, idle: bool, reason: str | None = None) -> int:
        def fake_wait(project, session_id, since_ms, binary, **kwargs):
            if reason is not None:
                kwargs["status"]["reason"] = reason
            return idle

        with mock.patch.object(chat_idle.Config, "load",
                               return_value=SimpleNamespace(opencode_bin="opencode")), \
                mock.patch.object(chat_idle, "wait_until_idle", side_effect=fake_wait) as wait, \
                mock.patch.object(chat_idle, "run_stop_hook") as hook:
            code = chat_idle.main([str(self.project), "ses_aaagent1", "1234"])
        self.assertEqual(wait.call_args.args,
                         (self.project, "ses_aaagent1", 1234, "opencode"))
        self.assertTrue(callable(wait.call_args.kwargs["alive"]))
        self.assertIsInstance(wait.call_args.kwargs["status"], dict)
        self.hook = hook
        return code

    def test_when_idle_the_stop_hook_takes_over(self):
        self.assertEqual(self.run_main(True), 0)
        self.hook.assert_called_once_with(self.project)
        self.assertIn("finished its reply", self.log.read_text())

    def test_when_it_times_out_the_marker_is_dropped(self):
        self.pending.write_text("{}")
        self.assertEqual(self.run_main(False), 0)
        self.hook.assert_not_called()
        self.assertFalse(self.pending.exists(), "a later Stop hook must not fire it by surprise")
        self.assertIn("did not finish in time", self.log.read_text())

    def test_when_the_chat_is_gone_the_marker_is_dropped(self):
        self.pending.write_text("{}")
        self.assertEqual(self.run_main(False, reason="gone"), 0)
        self.hook.assert_not_called()
        self.assertFalse(self.pending.exists(), "the chat is gone: no restart is wanted")
        text = self.log.read_text()
        self.assertIn("gone", text)
        self.assertNotIn("did not finish in time", text)

    def test_too_few_arguments_do_nothing(self):
        self.assertEqual(chat_idle.main([]), 0)
        self.assertEqual(chat_idle.main([str(self.project)]), 0)

    def test_a_failure_is_logged_and_never_raised(self):
        with mock.patch.object(chat_idle.Config, "load", side_effect=RuntimeError("boom")):
            self.assertEqual(chat_idle.main([str(self.project), "ses_x", "1"]), 0)
        self.assertIn("boom", self.log.read_text())


class StartWatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        (self.project / ".aaagent").mkdir(parents=True)
        self.chat = self.project / ".aaagent" / "chat.json"
        self.env_backup = dict(os.environ)
        self.addCleanup(self.restore_env)

    def restore_env(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    def write_chat(self, **data):
        self.chat.write_text(json.dumps(data))

    def test_an_opencode_chat_starts_the_detached_watcher(self):
        self.write_chat(session_id="ses_aaagent1", transcript_path=None,
                        backend="opencode", previous=None)
        with mock.patch.object(chat_idle.subprocess, "Popen") as popen:
            self.assertTrue(chat_idle.start_watcher(self.project))
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        self.assertEqual(argv[:5], [sys.executable, "-m", "aaagent.chat_idle",
                                    str(self.project), "ses_aaagent1"])
        self.assertTrue(argv[5].isdigit(), "since_ms is taken at spawn time")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(popen.call_args.kwargs[stream], subprocess.DEVNULL)
        self.assertEqual(popen.call_args.kwargs["cwd"], self.project)
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["AAAGENT_PROJECT"], str(self.project))
        self.assertEqual(env["PWD"], str(self.project))
        self.assertTrue(env["PYTHONPATH"].startswith(str(ROOT / "lib")))

    def test_a_claude_chat_does_not_start_the_watcher(self):
        self.write_chat(session_id="s1", transcript_path="/tmp/s1.jsonl", backend="claude")
        with mock.patch.object(chat_idle.subprocess, "Popen") as popen:
            self.assertFalse(chat_idle.start_watcher(self.project))
        popen.assert_not_called()

    def test_a_missing_chat_file_does_not_start_the_watcher(self):
        with mock.patch.object(chat_idle.subprocess, "Popen") as popen:
            self.assertFalse(chat_idle.start_watcher(self.project))
        popen.assert_not_called()

    def test_a_broken_chat_file_does_not_start_the_watcher(self):
        self.chat.write_text("{not json")
        with mock.patch.object(chat_idle.subprocess, "Popen") as popen:
            self.assertFalse(chat_idle.start_watcher(self.project))
        popen.assert_not_called()

    def test_an_opencode_chat_without_a_session_id_does_nothing(self):
        self.write_chat(backend="opencode")
        with mock.patch.object(chat_idle.subprocess, "Popen") as popen:
            self.assertFalse(chat_idle.start_watcher(self.project))
        popen.assert_not_called()


class RetryPrWatcherTest(unittest.TestCase):
    """`aaagent pr` in pr-auto mode asks for the watcher; a watcher failure is swallowed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()

    def retry_pr(self, mode, watcher):
        cfg = SimpleNamespace(branch_mode=mode)
        with mock.patch.object(branching, "open_batch", return_value={"branch": "fix/x"}), \
                mock.patch.object(branching, "finish", return_value=[]), \
                mock.patch.object(branching, "request_new_chat"), \
                mock.patch.object(branching, "last_closed", return_value={}), \
                mock.patch.object(chat_idle, "start_watcher", side_effect=watcher) as mocked:
            lines = branching.retry_pr(self.project, cfg)
        return lines, mocked

    def test_pr_auto_starts_the_watcher(self):
        lines, watcher = self.retry_pr("pr-auto", None)
        watcher.assert_called_once_with(self.project)
        self.assertTrue(any("This chat is replaced" in line for line in lines), lines)

    def test_plain_pr_mode_never_starts_the_watcher(self):
        lines, watcher = self.retry_pr("pr", None)
        watcher.assert_not_called()
        self.assertEqual(lines, [])

    def test_a_broken_watcher_does_not_break_aaagent_pr(self):
        lines, watcher = self.retry_pr("pr-auto", RuntimeError("boom"))
        watcher.assert_called_once_with(self.project)
        self.assertTrue(any("This chat is replaced" in line for line in lines), lines)


if __name__ == "__main__":
    unittest.main()
