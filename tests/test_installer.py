"""Installer helpers: assistant selection and the first user config."""

import io
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import installer  # noqa: E402
from aaagent.config import Config  # noqa: E402


class SelectionTest(unittest.TestCase):
    def test_defaults_when_nothing_is_installed(self):
        selection = installer.Selection([])
        self.assertEqual(selection.cursor, 0)
        self.assertEqual(selection.checked, {"claude", "opencode"})
        self.assertEqual(selection.result(), ["claude", "opencode"])

    def test_prechecked_installed_in_fixed_order(self):
        selection = installer.Selection(["opencode", "claude"])
        self.assertEqual(selection.checked, {"claude", "opencode"})
        self.assertEqual(selection.result(), ["claude", "opencode"])
        self.assertEqual(installer.Selection(["google"]).result(), ["google"])

    def test_movement_wraps_around(self):
        selection = installer.Selection([])
        for key, cursor in (("up", 2), ("down", 0), ("left", 2), ("right", 0),
                            ("k", 2), ("j", 0), ("h", 2), ("l", 0)):
            selection.key(key)
            self.assertEqual(selection.cursor, cursor, key)

    def test_space_toggles_the_current_row(self):
        selection = installer.Selection([])
        self.assertIsNone(selection.key("space"))
        self.assertEqual(selection.result(), ["opencode"])
        selection.key("down")
        selection.key("space")
        self.assertEqual(selection.result(), ["google", "opencode"])
        selection.key("space")
        self.assertEqual(selection.result(), ["opencode"])

    def test_number_keys_toggle_that_row(self):
        selection = installer.Selection([])
        selection.key("2")
        self.assertEqual(selection.result(), ["claude", "google", "opencode"])
        selection.key("1")
        selection.key("3")
        self.assertEqual(selection.result(), ["google"])
        selection.key("2")
        self.assertEqual(selection.result(), [])

    def test_all_none_and_unknown_keys(self):
        selection = installer.Selection([])
        selection.key("n")
        self.assertEqual(selection.result(), [])
        self.assertIsNone(selection.key("x"))
        selection.key("a")
        self.assertEqual(selection.result(), ["claude", "google", "opencode"])
        selection.key("n")
        self.assertEqual(selection.result(), [])

    def test_enter_and_cancel(self):
        selection = installer.Selection([])
        self.assertEqual(selection.key("enter"), "done")
        self.assertEqual(selection.key("q"), "cancel")
        self.assertEqual(selection.key("ctrl-c"), "cancel")


class SelectCommandTest(unittest.TestCase):
    def run_main(self, *args, stdin_text=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)), \
                redirect_stdout(out), redirect_stderr(err):
            code = installer.main(["select", *args])
        return code, out.getvalue(), err.getvalue()

    def test_assistants_forms(self):
        for value, expected in (
                ("all", "claude,google,opencode\n"),
                ("none", "\n"),
                ("Google,CLAUDE", "claude,google\n"),
                ("opencode, claude, opencode", "claude,opencode\n"),
                ("", "\n")):
            with self.subTest(value=value):
                code, out, err = self.run_main(f"--assistants={value}")
                self.assertEqual(code, 0)
                self.assertEqual(out, expected)
                self.assertEqual(err, "")

    def test_unknown_assistant_exits_two(self):
        code, out, err = self.run_main("--assistants=foo")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("foo", err)

    def test_non_interactive_defaults(self):
        for args, expected in (
                ((), "claude,opencode\n"),
                (("--installed=",), "claude,opencode\n"),
                (("--installed=google",), "google\n"),
                (("--installed=opencode,claude",), "claude,opencode\n")):
            with self.subTest(args=args):
                code, out, err = self.run_main(*args)
                self.assertEqual(code, 0)
                self.assertEqual(out, expected)
                self.assertEqual(err, "")

    def test_assistants_skips_the_prompt(self):
        with mock.patch.object(installer, "_interactive_selection") as interactive:
            code, out, err = self.run_main("--assistants=google", "--installed=claude")
        self.assertEqual(code, 0)
        self.assertEqual(out, "google\n")
        interactive.assert_not_called()

    def test_interactive_falls_back_on_dumb_terminal(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(installer, "_is_interactive", return_value=True), \
                mock.patch.dict(os.environ, {"TERM": "dumb"}), \
                mock.patch.object(sys, "stdin", io.StringIO("1 3\n")), \
                redirect_stdout(out), redirect_stderr(err):
            code = installer.main(["select", "--installed=google"])
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "claude,opencode\n")
        self.assertIn("Google (Antigravity CLI (agy)), installed", err.getvalue())


class LineFallbackTest(unittest.TestCase):
    def run_line(self, installed, text):
        selection = installer.Selection(installed)
        err = io.StringIO()
        code, result = installer._line_selection(selection, io.StringIO(text), err)
        return code, result, err.getvalue()

    def test_names_and_numbers(self):
        self.assertEqual(self.run_line([], "google, CLAUDE\n")[:2],
                         (0, ["claude", "google"]))
        self.assertEqual(self.run_line([], "2 3\n")[:2],
                         (0, ["google", "opencode"]))
        self.assertEqual(self.run_line([], "1,3\n")[:2],
                         (0, ["claude", "opencode"]))

    def test_empty_means_prechecked(self):
        self.assertEqual(self.run_line(["google"], "\n")[:2], (0, ["google"]))
        self.assertEqual(self.run_line([], "\n")[:2],
                         (0, ["claude", "opencode"]))

    def test_none_and_cancel(self):
        self.assertEqual(self.run_line(["google"], "none\n")[:2], (0, []))
        self.assertEqual(self.run_line(["google"], "q\n")[:2], (130, None))
        self.assertEqual(self.run_line(["google"], "")[:2], (130, None))

    def test_bad_answers_retry_then_exit_two(self):
        code, result, err = self.run_line([], "bogus\nnope\n999\n")
        self.assertEqual((code, result), (2, None))
        self.assertEqual(err.count("unknown choice"), 3)

    def test_bad_then_good(self):
        self.assertEqual(self.run_line([], "bogus\n2\n")[:2], (0, ["google"]))


@unittest.skipIf(sys.platform == "win32", "pty is POSIX-only")
class PtySelectTest(unittest.TestCase):
    def start(self, *args):
        import pty
        import termios

        master, slave = pty.openpty()
        initial = termios.tcgetattr(slave)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "lib") + os.pathsep + env.get("PYTHONPATH", "")
        env["TERM"] = "xterm-256color"
        child = subprocess.Popen(
            [sys.executable, "-m", "aaagent.installer", "select", *args],
            stdin=slave, stdout=subprocess.PIPE, stderr=slave, env=env,
            close_fds=True, text=True)
        return master, slave, child, initial

    def cleanup(self, child, master, slave):
        if child.poll() is None:
            child.kill()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if child.stdout is not None:
            try:
                child.stdout.close()
            except OSError:
                pass
        for fd in (master, slave):
            try:
                os.close(fd)
            except OSError:
                pass

    def read_until(self, master, needle, timeout=10.0):
        import select

        data = b""
        deadline = time.monotonic() + timeout
        while needle not in data and time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            ready, _, _ = select.select([master], [], [], max(0.0, min(0.2, remaining)))
            if not ready:
                continue
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
        self.assertIn(needle, data, f"screen text not seen; got {data!r}")
        return data

    def wait_child(self, child, master, timeout=10.0):
        import select

        deadline = time.monotonic() + timeout
        while child.poll() is None and time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.05)
            if not ready:
                continue
            try:
                os.read(master, 4096)
            except OSError:
                break
        if child.poll() is None:
            self.fail("the child did not exit within the timeout")
        child.wait(timeout=5)
        out = child.stdout.read() if child.stdout is not None else ""
        return out

    def test_down_arrow_space_enter_prints_only_the_result_line(self):
        master, slave, child, _ = self.start("--installed=google")
        try:
            self.read_until(master, b"Enter confirm")
            os.write(master, b"\x1b[B \r")
            out = self.wait_child(child, master)
            self.assertEqual(child.returncode, 0)
            self.assertEqual(out, "\n")
        finally:
            self.cleanup(child, master, slave)

    def test_q_cancels_with_130_and_restores_terminal_attributes(self):
        import termios

        master, slave, child, initial = self.start("--installed=google")
        try:
            self.read_until(master, b"Enter confirm")
            os.write(master, b"q")
            out = self.wait_child(child, master)
            self.assertEqual(child.returncode, 130)
            self.assertEqual(out, "")
            # macOS marks the pty with a pending-input flag while output is unread.
            termios.tcflush(slave, termios.TCIOFLUSH)
            self.assertEqual(termios.tcgetattr(slave), initial)
        finally:
            self.cleanup(child, master, slave)


@unittest.skipIf(sys.platform == "win32",
                 "select.select on a pipe is POSIX-only; Windows keys are tested via msvcrt")
class PosixKeyStreamTest(unittest.TestCase):
    def test_multiple_keys_and_lone_escape(self):
        r, w = os.pipe()
        self.addCleanup(lambda: os.close(r))
        os.write(w, b"\x1b[B \x1b")
        os.close(w)
        self.assertEqual(list(installer._posix_keys(r)), ["down", "space"])


class WindowsKeysTest(unittest.TestCase):
    def test_fake_msvcrt(self):
        chars = ["\x00", "H", "\x00", "P", "\x00", "K", "\x00", "M", "\xe0", "H",
                 " ", "\r", "q", "\x03"]
        fake = types.ModuleType("msvcrt")
        iterator = iter(chars)
        fake.getwch = lambda: next(iterator)
        with mock.patch.dict(sys.modules, {"msvcrt": fake}):
            keys = installer._win_keys()
            got = [next(keys) for _ in range(9)]
        self.assertEqual(got, ["up", "down", "left", "right", "up",
                               "space", "enter", "q", "ctrl-c"])


class ModelChoiceTest(unittest.TestCase):
    def test_antigravity_selection(self):
        for choices, expected in (
                (["antigravity/other", "antigravity/gemini-4-neon-high"],
                 "antigravity/gemini-4-neon-high"),
                (["antigravity/gemini-1-low", "antigravity/other-high",
                  "antigravity/gemini-2-high", "antigravity/gemini-3-high"],
                 "antigravity/gemini-2-high"),
                (["antigravity/foo", "antigravity/bar"], "antigravity/foo"),
                ([], "antigravity/gemini-4-neon-high")):
            with self.subTest(choices=choices):
                self.assertEqual(installer.choose_antigravity_model(choices), expected)

    def test_opencode_selection(self):
        for choices, expected in (
                (["opencode-go/other", "opencode-go/deepseek-v4.1-flash"],
                 "opencode-go/deepseek-v4.1-flash"),
                (["other/model", "opencode-go/glm-5.3-flash", "opencode-go/x"],
                 "opencode-go/glm-5.3-flash"),
                (["other/model"], "opencode-go/deepseek-v4.1-flash"),
                ([], "opencode-go/deepseek-v4.1-flash")):
            with self.subTest(choices=choices):
                self.assertEqual(installer.choose_opencode_model(choices), expected)

    def test_discovery_exception_means_the_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ,
                                {"AAAGENT_USER_CONFIG": str(Path(tmp) / "none.toml")}):
            with mock.patch.object(installer.models, "antigravity_choices",
                                   side_effect=RuntimeError("boom")):
                self.assertEqual(installer.discover_antigravity_model(),
                                 installer.AGY_FALLBACK)
            with mock.patch.object(installer.models, "worker_choices",
                                   side_effect=RuntimeError("boom")):
                self.assertEqual(installer.discover_opencode_model(),
                                 installer.OPENCODE_FALLBACK)


class InitConfigTest(unittest.TestCase):
    AGY = ["antigravity/other-high", "antigravity/gemini-4-neon-high"]
    OPENCODE = ["opencode-go/other", "opencode-go/deepseek-v4.1-flash"]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "sub" / "config.toml"

    def run_init(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(installer.models, "antigravity_choices",
                               return_value=list(self.AGY)) as agy_mock, \
                mock.patch.object(installer.models, "worker_choices",
                                  return_value=list(self.OPENCODE)) as opencode_mock, \
                mock.patch.dict(os.environ,
                                {"AAAGENT_USER_CONFIG": str(self.path)}), \
                redirect_stdout(out), redirect_stderr(err):
            code = installer.main(
                ["init-config", "--config", str(self.path), *args])
        return code, out.getvalue(), err.getvalue(), agy_mock, opencode_mock

    def load_cfg(self):
        with mock.patch.dict(os.environ,
                             {"AAAGENT_USER_CONFIG": str(self.path)}):
            return Config.load(None)

    def test_every_table_row(self):
        agy = "antigravity/gemini-4-neon-high"
        rows = [
            ("none", "none", {},
             "claude", {"worker1": "opencode", "worker2": "opencode"}, False, False),
            ("claude+opencode", "claude,opencode", {},
             "claude", {"worker1": "opencode", "worker2": "opencode"}, False, False),
            ("claude+google+opencode", "claude,google,opencode", {},
             "claude", {"worker1": "opencode", "worker2": "opencode"}, False, False),
            ("google+opencode", "google,opencode",
             {"orchestrator": {"model": agy}},
             "antigravity", {"worker1": "opencode", "worker2": "opencode"}, True, False),
            ("opencode", "opencode",
             {"orchestrator": {"model": "opencode-go/deepseek-v4.1-flash"}},
             "opencode", {"worker1": "opencode", "worker2": "opencode"}, False, True),
            ("claude+google", "claude,google",
             {"workers": {"worker1": {"model": agy},
                          "worker2": {"model": "sonnet"}}},
             "claude", {"worker1": "antigravity", "worker2": "claude"}, True, False),
            ("claude", "claude",
             {"workers": {"worker1": {"model": "sonnet"}}},
             "claude", {"worker1": "claude"}, False, False),
            ("google", "google",
             {"orchestrator": {"model": agy},
              "workers": {"worker1": {"model": agy}}},
             "antigravity", {"worker1": "antigravity"}, True, False),
        ]
        for name, selected, parsed_expected, planner, workers, uses_agy, uses_oc in rows:
            with self.subTest(row=name):
                if self.path.exists():
                    self.path.unlink()
                code, out, err, agy_mock, opencode_mock = self.run_init(
                    f"--selected={selected}")
                self.assertEqual(code, 0, err)
                self.assertEqual(out, f"created {self.path}\n")
                self.assertEqual(err, "")
                data = self.path.read_bytes()
                self.assertNotIn(b"\r\n", data)
                self.assertTrue(data.endswith(b"\n"))
                text = data.decode("utf-8")
                if parsed_expected == {}:
                    self.assertEqual(text, installer.TEMPLATE)
                else:
                    self.assertTrue(text.startswith(
                        "# aaagent user config. Only put overrides here; every option and its default\n"
                        "# is listed in config.default.toml in the aaagent folder.\n"))
                    self.assertIn(installer.INSTALLER_NOTE, text)
                parsed = tomllib.loads(text)
                self.assertEqual(parsed, parsed_expected)
                self.assertEqual(agy_mock.called, uses_agy)
                self.assertEqual(opencode_mock.called, uses_oc)
                cfg = self.load_cfg()
                self.assertEqual(cfg.planner_backend, planner)
                self.assertEqual(
                    {n: cfg.worker_backend(n) for n in cfg.worker_names()}, workers)

    def test_installed_is_used_when_selected_is_missing_or_empty(self):
        code, out, _, agy_mock, _ = self.run_init("--installed=google")
        self.assertEqual(code, 0)
        self.assertEqual(out, f"created {self.path}\n")
        self.assertTrue(agy_mock.called)
        self.assertEqual(self.load_cfg().worker_backend("worker1"), "antigravity")

        self.path.unlink()
        code, _, _, _, _ = self.run_init("--selected=", "--installed=claude")
        self.assertEqual(code, 0)
        parsed = tomllib.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"workers": {"worker1": {"model": "sonnet"}}})

    def test_existing_file_keeps_its_bytes(self):
        self.path.parent.mkdir(parents=True)
        content = b"# mine\r\n[orchestrator]\nmodel = 'x'\n"
        self.path.write_bytes(content)
        code, out, err, agy_mock, opencode_mock = self.run_init(
            "--selected=claude")
        self.assertEqual(code, 0)
        self.assertEqual(out, f"kept existing {self.path}\n")
        self.assertEqual(err, "")
        self.assertEqual(self.path.read_bytes(), content)
        agy_mock.assert_not_called()
        opencode_mock.assert_not_called()

    @unittest.skipIf(sys.platform == "win32", "symlinks need privileges on Windows")
    def test_broken_symlink_is_kept(self):
        self.path.parent.mkdir(parents=True)
        target = self.dir / "missing.toml"
        self.path.symlink_to(target)
        code, out, _, _, _ = self.run_init("--selected=claude")
        self.assertEqual(code, 0)
        self.assertEqual(out, f"kept existing {self.path}\n")
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(os.readlink(self.path), str(target))
        self.assertFalse(target.exists())

    def test_unknown_selected_exits_two(self):
        code, out, err, _, _ = self.run_init("--selected=bogus")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("bogus", err)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
