"""Wiring the opt-in sandbox into worker jobs, doctor checks and `with_settings`."""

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

from aaagent import backends, cli, sandbox, session, worker  # noqa: E402
from aaagent.config import Config, project_config_path  # noqa: E402

DS = "opencode-go/deepseek-v4.1-flash"
MODELS = "opencode-go/deepseek-v4.1-flash\nopencode-go/glm-5.3-flash\n"
HELP = "Usage: opencode\n  --standalone\n  --session, -s\n  --prompt\n"


class WithSettingsTest(unittest.TestCase):
    def test_merges_into_existing_settings(self):
        cmd = ["claude", "-p", "--settings",
               json.dumps({"permissions": {"allow": ["Read"]}}), "prompt"]
        out = backends.with_settings(cmd, {"sandbox": {"enabled": True}})
        self.assertEqual(len(out), len(cmd))
        self.assertEqual(out[:3], cmd[:3])
        self.assertEqual(out[-1], cmd[-1])
        settings = json.loads(out[out.index("--settings") + 1])
        self.assertEqual(settings["permissions"], {"allow": ["Read"]})
        self.assertTrue(settings["sandbox"]["enabled"])
        # The input list is not modified.
        self.assertEqual(json.loads(cmd[3]), {"permissions": {"allow": ["Read"]}})

    def test_inserts_settings_before_the_prompt(self):
        cmd = ["claude", "-p", "prompt"]
        out = backends.with_settings(cmd, {"sandbox": {"enabled": True}})
        self.assertEqual(out, ["claude", "-p", "--settings",
                               json.dumps({"sandbox": {"enabled": True}}), "prompt"])
        self.assertEqual(cmd, ["claude", "-p", "prompt"])

    def test_bad_existing_settings_are_replaced(self):
        cmd = ["claude", "--settings", "not json", "prompt"]
        out = backends.with_settings(cmd, {"sandbox": {"enabled": True}})
        self.assertEqual(json.loads(out[2]), {"sandbox": {"enabled": True}})


class StandaloneTest(unittest.TestCase):
    def test_inserts_after_run(self):
        cmd = ["opencode", "run", "--auto", "--agent", "aaagent-worker", "prompt"]
        self.assertEqual(worker._standalone(cmd),
                         ["opencode", "run", "--standalone", "--auto", "--agent",
                          "aaagent-worker", "prompt"])
        self.assertEqual(cmd, ["opencode", "run", "--auto", "--agent", "aaagent-worker",
                               "prompt"])

    def test_does_not_duplicate_standalone(self):
        cmd = ["opencode", "run", "--standalone", "--auto", "prompt"]
        self.assertEqual(worker._standalone(cmd), cmd)

    def test_leaves_a_server_command_alone(self):
        cmd = ["opencode", "run", "--server", "http://127.0.0.1:1", "prompt"]
        self.assertEqual(worker._standalone(cmd), cmd)

    def test_leaves_a_command_without_run_alone(self):
        cmd = ["opencode", "serve", "--port", "1234"]
        self.assertEqual(worker._standalone(cmd), cmd)


class _FakeProc:
    """A process whose stdout is empty and which exits 0."""

    def __init__(self, argv):
        self.argv = list(argv)
        self.pid = 424242
        self.stdout = io.StringIO("")

    def wait(self):
        return 0


class RunJobSandboxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.home = Path(self.tmp.name) / "home"
        (self.home / ".cache").mkdir(parents=True)
        self.env_backup = dict(os.environ)
        os.environ.update({
            "HOME": str(self.home),
            "AAAGENT_USER_CONFIG": str(Path(self.tmp.name) / "user.toml"),
            "AAAGENT_OPENCODE_BIN": "/usr/bin/opencode",
            "AAAGENT_CLAUDE_BIN": "/usr/bin/claude",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        os.environ.pop("AAAGENT_PROJECT", None)
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        (self.project / "README.md").write_text("hi\n")
        subprocess.run(["git", "add", "README.md"], cwd=self.project, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.project, check=True)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def config(self, sandbox_value: str) -> Config:
        return Config({"workers": {"sandbox": sandbox_value}, "flow": {}})

    def write_config(self, sandbox_value: str) -> None:
        """Write the whole project config: the tests start from a project without one."""
        path = project_config_path(self.project)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'[workers]\nsandbox = "{sandbox_value}"\n')

    def job(self, **over) -> dict:
        base = {
            "id": "job-1", "worker": "worker1", "task": "079-sandbox", "phase": "implement",
            "round": 1, "model": DS, "agent": "aaagent-worker", "prompt": "do it",
            "timeout": 30, "log": str(self.project / ".aaagent" / "logs" / "job.log"),
        }
        base.update(over)
        return base

    def run_job(self, job: dict, cfg: Config, which="/usr/bin/bwrap",
                disk_sandbox: str | None = None, macos: bool = False) -> list[str]:
        # run_job reads the sandbox setting from disk; by default that matches `cfg`, and the
        # tests that exercise a change pass what the file says instead.
        self.write_config(disk_sandbox if disk_sandbox is not None else cfg.worker_sandbox)
        captured: dict[str, list[str]] = {}

        def fake_popen(argv, *args, **kwargs):
            captured["argv"] = list(argv)
            return _FakeProc(argv)

        with mock.patch.object(worker.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(sandbox.shutil, "which", return_value=which), \
                mock.patch.object(sandbox, "is_macos", return_value=macos):
            worker.run_job(self.project, job, cfg, out=io.StringIO())
        return captured["argv"]

    def test_opencode_job_is_wrapped_in_bwrap(self):
        job = self.job()
        cfg = self.config("on")
        argv = self.run_job(job, cfg)
        wrapped = worker._standalone(backends.command(job, cfg))
        self.assertEqual(argv[0], "/usr/bin/bwrap")
        self.assertEqual(argv[-len(wrapped) - 1], "--")
        self.assertEqual(argv[-len(wrapped):], wrapped)
        self.assertIn("--chdir", argv)
        self.assertEqual(argv[argv.index("--chdir") + 1], str(self.project))

    def test_sandboxed_opencode_job_runs_standalone(self):
        job = self.job()
        argv = self.run_job(job, self.config("on"))
        inner = argv[argv.index("--") + 1:]
        run = inner.index("run")
        self.assertEqual(inner[run + 1], "--standalone")

    def test_unsandboxed_opencode_job_has_no_standalone(self):
        job = self.job()
        argv = self.run_job(job, self.config("off"))
        self.assertNotIn("--standalone", argv)

    def test_claude_job_has_no_standalone(self):
        job = self.job(model="sonnet", backend="claude")
        argv = self.run_job(job, self.config("on"))
        self.assertNotIn("--standalone", argv)

    def test_claude_job_gets_sandbox_settings(self):
        job = self.job(model="sonnet", backend="claude")
        cfg = self.config("on")
        argv = self.run_job(job, cfg)
        self.assertEqual(argv[0], "/usr/bin/claude")
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertTrue(settings["sandbox"]["enabled"])
        self.assertIn("permissions", settings)
        self.assertIn("hooks", settings)

    def test_commit_job_is_not_sandboxed(self):
        job = self.job(phase="commit", agent="aaagent-committer")
        cfg = self.config("on")
        argv = self.run_job(job, cfg)
        self.assertEqual(argv, backends.command(job, cfg))

    def test_sandbox_off_leaves_the_argv_unchanged(self):
        job = self.job()
        cfg = self.config("off")
        argv = self.run_job(job, cfg)
        self.assertEqual(argv, backends.command(job, cfg))

    def test_daemon_applies_sandbox_turned_on_on_disk(self):
        job = self.job()
        old_cfg = Config.load(self.project)  # loaded while the project config did not exist
        argv = self.run_job(job, old_cfg, disk_sandbox="on")
        self.assertEqual(argv[0], "/usr/bin/bwrap")

    def test_daemon_applies_sandbox_turned_off_on_disk(self):
        job = self.job()
        self.write_config("on")
        old_cfg = Config.load(self.project)
        argv = self.run_job(job, old_cfg, disk_sandbox="off")
        self.assertEqual(argv, backends.command(job, old_cfg))

    def test_unreadable_config_falls_back_to_the_loaded_one(self):
        job = self.job()
        cfg = self.config("on")
        # Patch the name worker.py looks up, not Config.load itself: gitutil also loads the
        # config and other modules must keep working.
        broken = mock.Mock()
        broken.load.side_effect = OSError("broken")
        with mock.patch.object(worker, "Config", broken):
            argv = self.run_job(job, cfg, disk_sandbox="off")
        self.assertEqual(argv[0], "/usr/bin/bwrap")

    def test_missing_bwrap_raises(self):
        job = self.job()
        cfg = self.config("on")
        with self.assertRaises(FileNotFoundError) as caught:
            self.run_job(job, cfg, which=None)
        self.assertIn("apt-get install bubblewrap", str(caught.exception))

    def test_missing_bwrap_on_macos_explains_linux_only(self):
        job = self.job()
        cfg = self.config("on")
        with self.assertRaises(FileNotFoundError) as caught:
            self.run_job(job, cfg, which=None, macos=True)
        message = str(caught.exception)
        self.assertIn("Linux-only", message)
        self.assertIn("aaagent sandbox off", message)
        self.assertNotIn("apt-get", message)

    def test_caller_turns_a_missing_bwrap_into_a_job_error(self):
        job = self.job()
        cfg = self.config("on")
        self.write_config("on")
        claimed = self.project / ".aaagent" / "queue" / "worker1" / "job-1.running.json"
        with mock.patch.object(sandbox, "is_macos", return_value=False), \
                mock.patch.object(sandbox.shutil, "which", return_value=None):
            result = worker._run_claimed(self.project, cfg, "worker1", job, claimed,
                                         "[worker1]", out=io.StringIO())
        self.assertEqual(result["status"], "error")
        self.assertIn("could not run", result["error"])
        self.assertIn("bubblewrap", result["error"])
        written = json.loads(worker.result_path(self.project, "job-1").read_text())
        self.assertEqual(written["status"], "error")


class DoctorSandboxTest(unittest.TestCase):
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

    def doctor(self, which=None, run_ok=True, macos: bool = False,
               claude: str | None = None):
        calls: list[list[str]] = []
        paths = {"git": "/usr/bin/git", "opencode": "/fake/opencode", **(which or {})}

        def fake_run(argv, *args, **kwargs):
            argv = list(argv)
            calls.append(argv)
            code = 0
            if argv and argv[0] == "/usr/bin/bwrap":
                code = 0 if run_ok else 1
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
            return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr="")

        def fake_which(name):
            return paths.get(name)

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

    def test_missing_bwrap_fails_when_sandbox_is_on(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n[workers]\nsandbox = "on"\n')
        code, out, _ = self.doctor()
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "bwrap (sandbox)").strip().startswith("FAIL"),
                        out)
        self.assertIn("apt-get install bubblewrap", out)
        self.assertIn("some checks failed.", out)

    def test_no_bwrap_line_when_sandbox_is_off(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n')
        code, out, _ = self.doctor()
        self.assertEqual(code, 0, out)
        self.assertNotIn("bwrap (sandbox)", out)
        self.assertNotIn("bwrap can create a sandbox", out)
        self.assertNotIn("socat (Claude Code sandbox)", out)

    def test_bwrap_probe_runs_when_present(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n[workers]\nsandbox = "on"\n')
        code, out, calls = self.doctor(which={"bwrap": "/usr/bin/bwrap"})
        self.assertEqual(code, 0, out)
        self.assertTrue(self.line_with(out, "bwrap can create a sandbox").strip().startswith("ok"),
                        out)
        self.assertTrue(any(call[:2] == ["/usr/bin/bwrap", "--ro-bind"] for call in calls))

    def test_bwrap_probe_failure_fails(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n[workers]\nsandbox = "on"\n')
        code, out, _ = self.doctor(which={"bwrap": "/usr/bin/bwrap"}, run_ok=False)
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "bwrap can create a sandbox").strip().startswith("FAIL"),
                        out)

    def test_socat_is_checked_for_a_claude_worker(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n[workers]\nsandbox = "on"\n'
                    '[workers.worker1]\nmodel = "sonnet"\n')
        code, out, _ = self.doctor(which={"bwrap": "/usr/bin/bwrap"})
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "socat (Claude Code sandbox)").strip().startswith("FAIL"),
                        out)

    def test_socat_is_not_checked_for_opencode_workers(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n[workers]\nsandbox = "on"\n')
        code, out, _ = self.doctor(which={"bwrap": "/usr/bin/bwrap",
                                          "socat": "/usr/bin/socat"})
        self.assertEqual(code, 0, out)
        self.assertNotIn("socat (Claude Code sandbox)", out)

    def test_macos_missing_bwrap_fails_for_opencode_workers(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n[workers]\nsandbox = "on"\n')
        code, out, _ = self.doctor(macos=True)
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "bwrap (sandbox)").strip().startswith("FAIL"), out)
        self.assertIn("Linux-only", out)
        self.assertIn("aaagent sandbox off", out)
        self.assertNotIn("apt-get", out)

    def test_macos_bwrap_probe_keeps_running_when_present(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n[workers]\nsandbox = "on"\n')
        code, out, calls = self.doctor(which={"bwrap": "/usr/bin/bwrap"}, macos=True)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.line_with(out, "bwrap can create a sandbox").strip().startswith("ok"),
                        out)
        self.assertTrue(any(call[:2] == ["/usr/bin/bwrap", "--ro-bind"] for call in calls))

    def test_macos_claude_only_passes_without_bwrap_or_socat(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n[workers]\nsandbox = "on"\n'
                    '[workers.worker1]\nmodel = "sonnet"\n')
        code, out, _ = self.doctor(macos=True, claude="/usr/bin/claude")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.line_with(out, "Claude Code sandbox").strip().startswith("ok"), out)
        self.assertNotIn("bwrap (sandbox)", out)
        self.assertNotIn("socat (Claude Code sandbox)", out)

    def test_linux_claude_worker_shows_the_socat_hint(self):
        self.config(f'[orchestrator]\nmodel = "{DS}"\n[workers]\nsandbox = "on"\n'
                    '[workers.worker1]\nmodel = "sonnet"\n')
        code, out, _ = self.doctor(which={"bwrap": "/usr/bin/bwrap"},
                                   claude="/usr/bin/claude")
        self.assertEqual(code, 1, out)
        self.assertTrue(self.line_with(out, "socat (Claude Code sandbox)").strip().startswith("FAIL"),
                        out)
        self.assertIn("sudo apt-get install socat", out)


if __name__ == "__main__":
    unittest.main()
