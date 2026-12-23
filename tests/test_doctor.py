"""`aaagent doctor`: the checks an opencode planner chat depends on."""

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

from aaagent import cli, sandbox, session  # noqa: E402
from aaagent.config import project_config_path  # noqa: E402

DS = "opencode-go/deepseek-v4.1-flash"
MODELS = "opencode-go/deepseek-v4.1-flash\nopencode-go/glm-5.3-flash\n"
HELP = "Usage: opencode\n  --standalone\n  --session, -s\n  --prompt\n"


class OpenCodeVersionTest(unittest.TestCase):
    def test_parses_the_version(self):
        self.assertEqual(cli._opencode_version("opencode v2.2.7"), (2, 2, 7))

    def test_parses_a_bare_version(self):
        self.assertEqual(cli._opencode_version("2.4.4\n"), (2, 4, 4))

    def test_garbage_is_none(self):
        self.assertIsNone(cli._opencode_version("garbage"))


class DoctorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        (self.project / ".aaagent").mkdir(parents=True)
        self.home = Path(self.tmp.name) / "home"
        agents = self.home / ".config" / "opencode" / "agents"
        agents.mkdir(parents=True)
        for name in ("aaagent-worker", "aaagent-committer", "aaagent-reviewer"):
            (agents / f"{name}.md").write_text("agent\n")
        self.env_backup = dict(os.environ)
        os.environ.update({
            "AAAGENT_USER_CONFIG": str(Path(self.tmp.name) / "none.toml"),
            "AAAGENT_PROJECT": str(self.project),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        os.environ.pop("AAAGENT_OPENCODE_BIN", None)
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        self.cwd = Path.cwd()
        os.chdir(self.project)
        self.home_patch = mock.patch.object(Path, "home", return_value=self.home)
        self.home_patch.start()

    def tearDown(self):
        self.home_patch.stop()
        os.chdir(self.cwd)
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def config(self, text: str) -> None:
        project_config_path(self.project).write_text(text)

    def doctor(self, help_text: str = HELP, version: str = "opencode v2.2.7",
               claude: str | None = None, raise_for: str | None = None,
               raise_exc: BaseException | None = None,
               macos: bool = False, agy: str | None = None,
               opencode: str | None = "/fake/opencode") -> tuple[int, str, list[list[str]]]:
        calls: list[list[str]] = []

        def fake_run(argv, *args, **kwargs):
            argv = list(argv)
            calls.append(argv)
            if raise_for is not None and raise_for in argv:
                raise raise_exc or subprocess.TimeoutExpired(argv, 30)
            stdout = ""
            if agy and argv[:1] == [agy]:
                if argv[1:] == ["models"]:
                    stdout = "gemini-4-neon-high Gemini Neon (High)\n"
            elif "auth" in argv and "list" in argv:
                stdout = "OpenCode Go\n"
            elif "auth" in argv and "status" in argv:
                stdout = json.dumps({"loggedIn": True})
            elif "models" in argv:
                stdout = MODELS
            elif "--help" in argv:
                stdout = help_text
            elif "--version" in argv:
                stdout = version
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

        def fake_which(name):
            if name == "git":
                return "/usr/bin/git"
            if name == "opencode":
                return opencode
            return None

        out = io.StringIO()
        with mock.patch.object(cli.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(cli.shutil, "which", side_effect=fake_which), \
                mock.patch.object(sandbox, "is_macos", return_value=macos), \
                mock.patch.object(session, "find_claude", return_value=claude), \
                mock.patch.object(cli.backends, "worker_claude", return_value=claude), \
                redirect_stdout(out):
            code = cli.cmd_doctor(None)
        return code, out.getvalue(), calls

    @staticmethod
    def line_with(out: str, text: str) -> str:
        return next(line for line in out.splitlines() if text in line)

    def test_opencode_planner_passes_without_claude(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        code, out, calls = self.doctor(claude=None)
        self.assertEqual(code, 0, out)
        self.assertIn(f"planner: {DS} (opencode)", out)
        self.assertIn("opencode v2.2.7 (planner chat verified on v2.2.7)", out)
        self.assertTrue(self.line_with(out, "claude CLI").strip().startswith("warn"), out)
        self.assertIn("all good.", out)
        self.assertTrue(any("--help" in call for call in calls))
        self.assertTrue(any("--version" in call for call in calls))

    def test_antigravity_planner_checks_agy_and_does_not_require_claude(self):
        agy = str(ROOT / "tests" / "fake_agy.py")
        os.environ["AAAGENT_AGY_BIN"] = agy
        self.config('[orchestrator]\nmodel = "antigravity/gemini-4-neon-high"\n')
        code, out, calls = self.doctor(claude=None, agy=agy)
        self.assertEqual(code, 0, out)
        self.assertIn("planner: antigravity/gemini-4-neon-high (antigravity)", out)
        self.assertIn("agy logged in", out)
        self.assertTrue(self.line_with(out, "claude CLI").strip().startswith("warn"), out)
        self.assertIn("all good.", out)
        self.assertTrue(any(argv[:2] == [agy, "login"] for argv in calls))

    def test_old_opencode_help_fails(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor(help_text="Usage: opencode\n  --session\n  --prompt\n")
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "opencode supports the planner chat").strip()
                        .startswith("FAIL"), out)
        self.assertIn("some checks failed.", out)

    def test_default_claude_planner_still_requires_claude(self):
        code, out, _ = self.doctor(claude=None)
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "claude CLI").strip().startswith("FAIL"), out)
        self.assertIn("some checks failed.", out)

    def test_newer_opencode_prints_the_info_line(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor(version="opencode v2.3.0")
        self.assertEqual(code, 0, out)
        self.assertIn("opencode v2.3.0 (planner chat verified on v2.2.7)", out)
        self.assertIn("newer versions are expected to work", out)

    def test_old_opencode_version_only_warns(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor(version="opencode v2.1.0")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.line_with(out, "opencode v2.1.0").strip().startswith("warn"), out)
        self.assertNotIn("newer versions are expected to work", out)

    def test_models_timeout_is_a_failed_check_not_a_crash(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor(
            raise_for="models",
            raise_exc=subprocess.TimeoutExpired(["opencode", "models"], 60))
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "planner:").strip().startswith("FAIL"), out)
        self.assertIn("some checks failed.", out)

    def test_auth_list_oserror_is_a_failed_check_not_a_crash(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor(raise_for="auth", raise_exc=OSError("cannot run opencode"))
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "opencode logged in").strip().startswith("FAIL"), out)
        self.assertIn("some checks failed.", out)

    def test_worker_without_a_model_is_a_failed_check_not_a_crash(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n[workers.worker1]\nthinking = "high"\n')
        code, out, _ = self.doctor()
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "worker worker1").strip().startswith("FAIL"), out)
        self.assertIn("some checks failed.", out)

    def test_tmux_hint_on_linux_is_apt_get(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor(macos=False)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.line_with(out, "tmux (optional").strip().startswith("warn"), out)
        self.assertIn("sudo apt-get install tmux", out)

    def test_tmux_hint_on_macos_is_brew(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor(macos=True)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.line_with(out, "tmux (optional").strip().startswith("warn"), out)
        self.assertIn("brew install tmux", out)
        self.assertNotIn("apt-get", out)

    def test_claude_planner_and_worker_pass_without_opencode(self):
        os.environ["AAAGENT_OPENCODE_BIN"] = str(Path(self.tmp.name) / "no-opencode")
        self.config('[orchestrator]\nmodel = "opus"\n[workers.worker1]\nmodel = "sonnet"\n')
        code, out, calls = self.doctor(opencode=None, claude="/fake/claude")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.line_with(out, "opencode (").strip().startswith("warn"), out)
        self.assertIn("all good.", out)
        self.assertFalse(any(call[-1:] == ["models"] for call in calls), out)

    def test_antigravity_planner_and_worker_pass_without_opencode_or_claude(self):
        os.environ["AAAGENT_OPENCODE_BIN"] = str(Path(self.tmp.name) / "no-opencode")
        agy = str(ROOT / "tests" / "fake_agy.py")
        os.environ["AAAGENT_AGY_BIN"] = agy
        self.config('[orchestrator]\nmodel = "antigravity/gemini-4-neon-high"\n'
                    '[workers.worker1]\nmodel = "antigravity/gemini-4-neon-high"\n')
        code, out, _ = self.doctor(opencode=None, claude=None, agy=agy)
        self.assertEqual(code, 0, out)
        self.assertIn("planner: antigravity/gemini-4-neon-high (antigravity)", out)
        self.assertIn("worker worker1: antigravity/gemini-4-neon-high (antigravity)", out)
        self.assertTrue(self.line_with(out, "opencode (").strip().startswith("warn"), out)
        self.assertIn("all good.", out)

    def test_unused_opencode_is_installed_without_running_models(self):
        self.config('[orchestrator]\nmodel = "opus"\n[workers.worker1]\nmodel = "sonnet"\n')
        code, out, calls = self.doctor(claude="/fake/claude")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.line_with(out, "opencode (").strip().startswith("ok"), out)
        self.assertIn("all good.", out)
        self.assertFalse(any(call[0] == "/fake/opencode" and call[-1:] == ["models"]
                             for call in calls), out)

    def test_opencode_worker_requires_opencode(self):
        os.environ["AAAGENT_OPENCODE_BIN"] = str(Path(self.tmp.name) / "no-opencode")
        self.config(f'[orchestrator]\nmodel = "opus"\n'
                    f'[workers.worker1]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor(opencode=None, claude="/fake/claude")
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "opencode (").strip().startswith("FAIL"), out)
        self.assertIn("some checks failed.", out)

    def test_opencode_reviewer_requires_opencode(self):
        os.environ["AAAGENT_OPENCODE_BIN"] = str(Path(self.tmp.name) / "no-opencode")
        self.config('[orchestrator]\nmodel = "opus"\n'
                    '[workers.worker1]\nmodel = "sonnet"\n'
                    f'[reviewer]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor(opencode=None, claude="/fake/claude")
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "opencode (").strip().startswith("FAIL"), out)
        self.assertIn("some checks failed.", out)

    def test_broken_worker_does_not_hide_an_opencode_worker(self):
        os.environ["AAAGENT_OPENCODE_BIN"] = str(Path(self.tmp.name) / "no-opencode")
        self.config('[orchestrator]\nmodel = "opus"\n'
                    '[workers.worker1]\nthinking = "high"\n'
                    f'[workers.worker2]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor(opencode=None, claude="/fake/claude")
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "opencode (").strip().startswith("FAIL"), out)
        self.assertTrue(self.line_with(out, "worker worker1: no model").strip().startswith("FAIL"), out)
        self.assertIn("some checks failed.", out)


class AttachHelpTest(unittest.TestCase):
    def test_attach_help_shows_linux_and_macos_examples(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            cli.build_parser().parse_args(["attach", "--help"])
        self.assertEqual(caught.exception.code, 0)
        text = out.getvalue()
        self.assertIn("xclip", text)
        self.assertIn("screencapture", text)
        self.assertIn("aaagent attach shot.png", text)


if __name__ == "__main__":
    unittest.main()
