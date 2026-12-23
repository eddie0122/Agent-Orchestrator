"""macOS support: installer scripts, opencode/claude binary discovery.

The shell-script checks read the scripts statically and run the portable helper with
bash on temp files; the Python checks mock the platform so they also pass on Linux.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import backends, config  # noqa: E402
from aaagent.config import Config  # noqa: E402

REALPATH_HELPER = """realpath_portable() {
  python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"
}"""

VSCODE_APP_CLI = "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"
VSCODE_HOME_APP_CLI = "$HOME/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"


def find_bash():
    if Path("/bin/bash").is_file():
        return "/bin/bash"
    return shutil.which("bash")


def env_without(*names):
    env = {k: v for k, v in os.environ.items() if k not in names}
    return mock.patch.dict(os.environ, env, clear=True)


class ShellScriptTest(unittest.TestCase):
    def script(self, name: str) -> str:
        return (ROOT / name).read_text()

    def test_bash_syntax(self):
        bash = find_bash()
        if not bash:
            self.skipTest("no bash available")
        for name in ("install.sh", "uninstall.sh"):
            result = subprocess.run([bash, "-n", str(ROOT / name)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, f"{name}: {result.stderr}")

    def test_no_gnu_readlink_f_and_portable_realpath_helper(self):
        for name in ("install.sh", "uninstall.sh"):
            text = self.script(name)
            self.assertIsNone(re.search(r"readlink\s+-\w*f", text), name)
            self.assertIn(REALPATH_HELPER, text, name)
            self.assertIn("os.path.realpath", text, name)

    def test_realpath_portable_helper_prints_realpath(self):
        bash = find_bash()
        if not bash:
            self.skipTest("no bash available")
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "real.txt"
            target.write_text("x\n")
            link = Path(d) / "link.txt"
            link.symlink_to(target)
            script = REALPATH_HELPER + '\nrealpath_portable "$1"\n'
            result = subprocess.run([bash, "-c", script, "x", str(link)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), os.path.realpath(link))

    def test_install_sh_has_macos_support(self):
        text = self.script("install.sh")
        for needle in ("Darwin", "brew install tmux", "https://brew.sh",
                       "$HOME/.zshrc", "$HOME/.bash_profile", "$HOME/.bashrc",
                       VSCODE_APP_CLI, VSCODE_HOME_APP_CLI, "RC_FILE", "source $RC_FILE"):
            self.assertIn(needle, text)

    def test_uninstall_sh_has_macos_support(self):
        text = self.script("uninstall.sh")
        for needle in (VSCODE_APP_CLI, VSCODE_HOME_APP_CLI, "~/.bashrc", "~/.zshrc",
                       "~/.bash_profile"):
            self.assertIn(needle, text)
        self.assertIn("The PATH line added to your shell rc file (~/.bashrc, ~/.zshrc "
                      "or ~/.bash_profile)", text)


class ConfigOpencodeBinTest(unittest.TestCase):
    def test_env_wins_over_config_and_absolute_paths_are_returned_exactly(self):
        env_bin = "/custom/env/opencode"
        cfg_bin = "/custom/config/opencode"
        with env_without("AAAGENT_OPENCODE_BIN"):
            with mock.patch.dict(os.environ, {"AAAGENT_OPENCODE_BIN": env_bin}):
                with mock.patch.object(config, "is_macos", return_value=True), \
                     mock.patch.object(shutil, "which", return_value=None):
                    cfg = Config({"workers": {"opencode_bin": cfg_bin}})
                    self.assertEqual(cfg.opencode_bin, env_bin)

    def test_configured_paths_with_slash_returned_exactly_on_macos(self):
        with env_without("AAAGENT_OPENCODE_BIN"):
            with tempfile.TemporaryDirectory() as d:
                existing = Path(d) / "cand"
                existing.write_text("#!/bin/sh\n")
                for value in ("/no/such/opencode", "./bin/opencode"):
                    with mock.patch.object(config, "is_macos", return_value=True), \
                         mock.patch.object(shutil, "which", return_value=None), \
                         mock.patch.object(config, "macos_opencode_candidates",
                                           return_value=[existing]):
                        cfg = Config({"workers": {"opencode_bin": value}})
                        self.assertEqual(cfg.opencode_bin, value)

    def test_macos_bare_command_resolves_to_first_existing_candidate(self):
        with env_without("AAAGENT_OPENCODE_BIN"):
            with tempfile.TemporaryDirectory() as d:
                missing = Path(d) / "missing"
                first = Path(d) / "first"
                second = Path(d) / "second"
                first.write_text("#!/bin/sh\n")
                second.write_text("#!/bin/sh\n")
                with mock.patch.object(config, "is_macos", return_value=True), \
                     mock.patch.object(shutil, "which", return_value=None), \
                     mock.patch.object(config, "macos_opencode_candidates",
                                       return_value=[missing, first, second]):
                    cfg = Config({"workers": {"opencode_bin": ""}})
                    self.assertEqual(cfg.opencode_bin, str(first))

    def test_macos_bare_command_without_candidates_is_unchanged(self):
        with env_without("AAAGENT_OPENCODE_BIN"):
            with tempfile.TemporaryDirectory() as d:
                missing = Path(d) / "missing"
                with mock.patch.object(config, "is_macos", return_value=True), \
                     mock.patch.object(shutil, "which", return_value=None), \
                     mock.patch.object(config, "macos_opencode_candidates",
                                       return_value=[missing]):
                    cfg = Config({"workers": {"opencode_bin": ""}})
                    self.assertEqual(cfg.opencode_bin, "opencode")

    def test_linux_never_uses_macos_candidates(self):
        with env_without("AAAGENT_OPENCODE_BIN"):
            with tempfile.TemporaryDirectory() as d:
                existing = Path(d) / "opencode"
                existing.write_text("#!/bin/sh\n")
                with mock.patch.object(config, "is_macos", return_value=False), \
                     mock.patch.object(shutil, "which", return_value=None), \
                     mock.patch.object(config, "macos_opencode_candidates",
                                       return_value=[existing]):
                    cfg = Config({"workers": {"opencode_bin": ""}})
                    self.assertEqual(cfg.opencode_bin, "opencode")

    def test_path_found_bare_command_is_unchanged(self):
        with env_without("AAAGENT_OPENCODE_BIN"):
            with tempfile.TemporaryDirectory() as d:
                existing = Path(d) / "opencode"
                existing.write_text("#!/bin/sh\n")
                with mock.patch.object(config, "is_macos", return_value=True), \
                     mock.patch.object(shutil, "which", return_value="/usr/bin/opencode"), \
                     mock.patch.object(config, "macos_opencode_candidates",
                                       return_value=[existing]):
                    cfg = Config({"workers": {"opencode_bin": ""}})
                    self.assertEqual(cfg.opencode_bin, "opencode")

    def test_macos_opencode_candidates_order(self):
        home = Path("/tmp/aaagent-fake-home")
        with mock.patch.object(Path, "home", return_value=home):
            self.assertEqual(config.macos_opencode_candidates("opencode"), [
                home / ".opencode" / "bin" / "opencode",
                home / ".local" / "bin" / "opencode",
                Path("/opt/homebrew/bin/opencode"),
                Path("/usr/local/bin/opencode"),
            ])


class FindClaudeMacosTest(unittest.TestCase):
    def cfg(self, claude_bin: str = "") -> Config:
        orchestrator = {"claude_bin": claude_bin} if claude_bin else {}
        return Config({"orchestrator": orchestrator, "workers": {}})

    def test_macos_homebrew_fallback_returns_first_existing(self):
        with env_without("AAAGENT_CLAUDE_BIN"), tempfile.TemporaryDirectory() as d:
            home = Path(d) / "home"
            home.mkdir()
            missing = Path(d) / "missing"
            existing = Path(d) / "brew-claude"
            existing.write_text("#!/bin/sh\n")
            with mock.patch.object(Path, "home", return_value=home), \
                 mock.patch.object(shutil, "which", return_value=None), \
                 mock.patch.object(backends, "is_macos", return_value=True), \
                 mock.patch.object(backends, "MACOS_CLAUDE_FALLBACKS",
                                   (str(missing), str(existing))):
                self.assertEqual(backends.find_claude(self.cfg()), str(existing))

    def test_macos_fallback_not_used_on_linux(self):
        with env_without("AAAGENT_CLAUDE_BIN"), tempfile.TemporaryDirectory() as d:
            home = Path(d) / "home"
            home.mkdir()
            existing = Path(d) / "brew-claude"
            existing.write_text("#!/bin/sh\n")
            with mock.patch.object(Path, "home", return_value=home), \
                 mock.patch.object(shutil, "which", return_value=None), \
                 mock.patch.object(backends, "is_macos", return_value=False), \
                 mock.patch.object(backends, "MACOS_CLAUDE_FALLBACKS", (str(existing),)):
                self.assertIsNone(backends.find_claude(self.cfg()))

    def test_path_match_wins_over_macos_fallback(self):
        with env_without("AAAGENT_CLAUDE_BIN"), tempfile.TemporaryDirectory() as d:
            home = Path(d) / "home"
            home.mkdir()
            existing = Path(d) / "brew-claude"
            existing.write_text("#!/bin/sh\n")
            with mock.patch.object(Path, "home", return_value=home), \
                 mock.patch.object(shutil, "which", return_value="/usr/bin/claude"), \
                 mock.patch.object(backends, "is_macos", return_value=True), \
                 mock.patch.object(backends, "MACOS_CLAUDE_FALLBACKS", (str(existing),)):
                self.assertEqual(backends.find_claude(self.cfg()), "/usr/bin/claude")

    def test_home_candidates_win_over_macos_fallback(self):
        for sub in ((".local", "bin"), (".claude", "local")):
            with self.subTest(sub="/".join(sub)):
                with env_without("AAAGENT_CLAUDE_BIN"), tempfile.TemporaryDirectory() as d:
                    home = Path(d) / "home"
                    local = home.joinpath(*sub, "claude")
                    local.parent.mkdir(parents=True)
                    local.write_text("#!/bin/sh\n")
                    existing = Path(d) / "brew-claude"
                    existing.write_text("#!/bin/sh\n")
                    with mock.patch.object(Path, "home", return_value=home), \
                         mock.patch.object(shutil, "which", return_value=None), \
                         mock.patch.object(backends, "is_macos", return_value=True), \
                         mock.patch.object(backends, "MACOS_CLAUDE_FALLBACKS",
                                           (str(existing),)):
                        self.assertEqual(backends.find_claude(self.cfg()), str(local))

    def test_env_bin_is_returned_exactly(self):
        with mock.patch.dict(os.environ, {"AAAGENT_CLAUDE_BIN": "/custom/claude"}):
            with mock.patch.object(backends, "is_macos", return_value=True):
                self.assertEqual(backends.find_claude(self.cfg()), "/custom/claude")

    def test_configured_but_missing_bin_returns_none(self):
        with env_without("AAAGENT_CLAUDE_BIN"), tempfile.TemporaryDirectory() as d:
            home = Path(d) / "home"
            home.mkdir()
            existing = Path(d) / "brew-claude"
            existing.write_text("#!/bin/sh\n")
            missing = Path(d) / "configured-missing"
            with mock.patch.object(Path, "home", return_value=home), \
                 mock.patch.object(shutil, "which", return_value="/usr/bin/claude"), \
                 mock.patch.object(backends, "is_macos", return_value=True), \
                 mock.patch.object(backends, "MACOS_CLAUDE_FALLBACKS", (str(existing),)):
                self.assertIsNone(backends.find_claude(self.cfg(str(missing))))


class AaagentLauncherPythonVersionTest(unittest.TestCase):
    def test_old_python_gives_one_clear_message_and_no_traceback(self):
        launcher = ROOT / "bin" / "aaagent"
        script = (
            "import runpy, sys\n"
            "sys.version_info = (3, 9, 6)\n"
            f"runpy.run_path({str(launcher)!r}, run_name='__main__')\n"
        )
        result = subprocess.run([sys.executable, "-c", script],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("3.11", result.stderr)
        self.assertIn("3.9.6", result.stderr)
        self.assertIn(sys.executable, result.stderr)
        self.assertIn("PATH", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
