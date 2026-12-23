"""The opt-in sandbox building blocks: config getters, bwrap argv, Claude settings."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import sandbox  # noqa: E402
from aaagent.config import Config  # noqa: E402


def bwrap_usable() -> bool:
    """Whether bwrap is installed and can create a sandbox here (not inside another one)."""
    path = shutil.which("bwrap")
    if not path:
        return False
    try:
        return subprocess.run(
            [path, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "true"],
            capture_output=True, timeout=10, stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class SandboxConfigTest(unittest.TestCase):
    def cfg(self, **workers):
        return Config({"workers": workers})

    def test_defaults(self):
        cfg = self.cfg()
        self.assertEqual(cfg.worker_sandbox, "off")
        self.assertEqual(cfg.sandbox_writable, ["~/.cache", "~/.npm"])
        self.assertEqual(cfg.sandbox_hide, [".env", ".env.*"])
        self.assertEqual(cfg.sandbox_allowed_domains, [])

    def test_sandbox_on_values(self):
        for value in (True, "on", "ON", " true "):
            with self.subTest(value=value):
                self.assertEqual(self.cfg(sandbox=value).worker_sandbox, "on")
        for value in ("nope", False, "", None):
            with self.subTest(value=value):
                self.assertEqual(self.cfg(sandbox=value).worker_sandbox, "off")

    def test_lists_are_normalized(self):
        cfg = self.cfg(sandbox_writable="~/x",
                       sandbox_hide=["a", 1, None, "b"],
                       sandbox_allowed_domains=("api.example.com", 2))
        self.assertEqual(cfg.sandbox_writable, ["~/x"])
        self.assertEqual(cfg.sandbox_hide, ["a", "b"])
        self.assertEqual(cfg.sandbox_allowed_domains, ["api.example.com"])

    def test_missing_or_bad_workers_table_is_tolerated(self):
        for data in ({}, {"workers": None}, {"workers": "nope"}):
            with self.subTest(data=data):
                cfg = Config(data)
                self.assertEqual(cfg.worker_sandbox, "off")
                self.assertEqual(cfg.sandbox_writable, ["~/.cache", "~/.npm"])


class SandboxCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        (self.home / ".cache").mkdir(parents=True)
        self.env_backup = dict(os.environ)
        os.environ.update({
            "HOME": str(self.home),
            "AAAGENT_USER_CONFIG": str(self.root / "user.toml"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        self.project = self.root / "proj"
        self.project.mkdir()
        self.git("init", "-q")
        (self.project / "README.md").write_text("hi\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")
        self.cfg = Config({"workers": {}})

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.project), *args],
                              check=True, capture_output=True, text=True).stdout

    def worktree(self, name="wt"):
        path = self.root / name
        self.git("worktree", "add", "-q", "-b", name, str(path))
        return path

    def bwrap(self, *, project=None, workdir=None, task_id="t", phase="implement",
              cmd=None, cfg=None):
        with mock.patch.object(sandbox.shutil, "which", return_value="/usr/bin/bwrap"):
            return sandbox.bwrap_argv(
                cmd or ["true"],
                project=project or self.project,
                workdir=workdir or self.project,
                task_id=task_id, phase=phase, cfg=cfg or self.cfg)

    @staticmethod
    def pairs(argv, flag):
        return [(argv[i + 1], argv[i + 2]) for i, token in enumerate(argv)
                if token == flag and i + 2 < len(argv)]

    def task_file(self, task_id, name, text="x\n"):
        path = self.project / ".aaagent" / "tasks" / task_id / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class PlatformHintTest(unittest.TestCase):
    def test_is_macos_follows_sys_platform(self):
        with mock.patch.object(sandbox.sys, "platform", "darwin"):
            self.assertTrue(sandbox.is_macos())
        with mock.patch.object(sandbox.sys, "platform", "linux"):
            self.assertFalse(sandbox.is_macos())

    def test_linux_hints_equal_the_apt_get_commands(self):
        with mock.patch.object(sandbox, "is_macos", return_value=False):
            self.assertEqual(sandbox.bwrap_install_hint(), "sudo apt-get install bubblewrap")
            self.assertEqual(sandbox.socat_install_hint(), "sudo apt-get install socat")
            self.assertEqual(sandbox.tmux_install_hint(), "sudo apt-get install tmux")

    def test_macos_hints_point_at_claude_and_brew(self):
        with mock.patch.object(sandbox, "is_macos", return_value=True):
            bwrap = sandbox.bwrap_install_hint()
            socat = sandbox.socat_install_hint()
            self.assertIn("Linux-only", bwrap)
            self.assertIn("aaagent sandbox off", bwrap)
            self.assertIn("Claude", bwrap)
            self.assertNotIn("apt-get", bwrap)
            self.assertNotIn("apt-get", socat)
            self.assertIn("Claude", socat)
            self.assertEqual(sandbox.tmux_install_hint(), "brew install tmux")


class BwrapArgvTest(SandboxCase):
    def test_shared_tree_base_flags_binds_and_chdir(self):
        cmd = ["opencode", "run", "--", "prompt"]
        argv = self.bwrap(cmd=cmd)
        self.assertEqual(argv[:11], [
            "/usr/bin/bwrap", "--die-with-parent",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
        ])
        binds = self.pairs(argv, "--bind")
        project = str(self.project.resolve())
        self.assertIn((project, project), binds)
        self.assertEqual(argv[-len(cmd) - 3:],
                         ["--chdir", str(self.project), "--", *cmd])

    def test_home_dirs_are_expanded_and_only_existing_ones_bound(self):
        argv = self.bwrap()
        targets = [target for _, target in self.pairs(argv, "--bind")]
        cache = str((self.home / ".cache").resolve())
        self.assertIn(cache, targets)
        self.assertNotIn(str((self.home / ".npm").resolve()), targets)
        self.assertNotIn("~/.cache", argv)

    def test_worktree_binds_the_worktree_and_the_common_git_dir(self):
        wt = self.worktree()
        argv = self.bwrap(workdir=wt)
        binds = self.pairs(argv, "--bind")
        self.assertIn((str(wt.resolve()), str(wt.resolve())), binds)
        common = sandbox.git_common_dir(wt)
        self.assertIsNotNone(common)
        self.assertIn((str(common), str(common)), binds)
        self.assertEqual(argv[-4:], ["--chdir", str(wt), "--", "true"])

    def test_protected_files_are_read_only_after_the_writable_binds(self):
        plan = self.task_file("t", "plan.md")
        review = self.task_file("t", "review-1.md")
        report = self.task_file("t", "report-1.md")
        argv = self.bwrap(phase="implement")
        protected = {str(p.resolve()) for p in (plan, review)}
        ro = [i for i, token in enumerate(argv) if token == "--ro-bind"
              and argv[i + 2] in protected]
        self.assertEqual(len(ro), 2)
        bind_at = [i for i, token in enumerate(argv) if token == "--bind"]
        self.assertTrue(bind_at)
        self.assertGreater(min(ro), max(bind_at))

        argv = self.bwrap(phase="review")
        bound = [target for _, target in self.pairs(argv, "--ro-bind")]
        self.assertIn(str(plan.resolve()), bound)
        self.assertIn(str(report.resolve()), bound)
        self.assertNotIn(str(review.resolve()), bound)

    def test_hidden_files_are_masked_with_dev_null_once(self):
        env = self.project / ".env"
        env.write_text("SECRET=1\n")
        (self.project / ".env.local").write_text("X=1\n")
        (self.project / ".env.example").write_text("X=\n")
        wt = self.worktree()
        (wt / ".env").symlink_to(env)
        argv = self.bwrap(workdir=wt)
        targets = [target for source, target in self.pairs(argv, "--ro-bind")
                   if source == "/dev/null"]
        resolved_env = str(env.resolve())
        self.assertIn(resolved_env, targets)
        self.assertEqual(targets.count(resolved_env), 1)
        self.assertIn(str((self.project / ".env.local").resolve()), targets)
        self.assertNotIn(str((self.project / ".env.example").resolve()), targets)

    def test_missing_bwrap_on_linux_raises_a_helpful_error(self):
        with mock.patch.object(sandbox, "is_macos", return_value=False), \
                mock.patch.object(sandbox.shutil, "which", return_value=None):
            with self.assertRaises(FileNotFoundError) as caught:
                sandbox.bwrap_argv(["true"], project=self.project, workdir=self.project,
                                   task_id="t", phase="implement", cfg=self.cfg)
        message = str(caught.exception)
        self.assertIn("bwrap is not installed", message)
        self.assertIn("sudo apt-get install bubblewrap", message)

    def test_missing_bwrap_on_macos_explains_linux_only(self):
        with mock.patch.object(sandbox, "is_macos", return_value=True), \
                mock.patch.object(sandbox.shutil, "which", return_value=None):
            with self.assertRaises(FileNotFoundError) as caught:
                sandbox.bwrap_argv(["true"], project=self.project, workdir=self.project,
                                   task_id="t", phase="implement", cfg=self.cfg)
        message = str(caught.exception)
        self.assertIn("bwrap is not installed", message)
        self.assertIn("Linux-only", message)
        self.assertIn("aaagent sandbox off", message)
        self.assertIn("Claude", message)
        self.assertNotIn("apt-get", message)

    @unittest.skipUnless(bwrap_usable(),
                         "bwrap is missing or cannot create a sandbox here (e.g. inside one)")
    def test_real_bwrap_cannot_write_outside_the_worktree(self):
        argv = sandbox.bwrap_argv(
            ["sh", "-c", "echo ok > inside.txt; echo x > $HOME/outside.txt"],
            project=self.project, workdir=self.project, task_id="t", phase="implement",
            cfg=self.cfg)
        subprocess.run(argv, check=False, timeout=30)
        self.assertTrue((self.project / "inside.txt").is_file())
        self.assertFalse((self.home / "outside.txt").exists())


class ClaudeSandboxTest(SandboxCase):
    def test_shape(self):
        (self.project / ".env").write_text("SECRET=1\n")
        cfg = Config({"workers": {"sandbox_allowed_domains": ["api.example.com"]}})
        settings = sandbox.claude_sandbox(self.project, self.project, cfg)
        self.assertTrue(settings["enabled"])
        self.assertTrue(settings["failIfUnavailable"])
        self.assertTrue(settings["autoAllowBashIfSandboxed"])
        self.assertFalse(settings["allowUnsandboxedCommands"])
        self.assertNotIn(str(self.project.resolve()),
                         settings["filesystem"]["allowWrite"])
        self.assertIn(str((self.project / ".env").resolve()),
                      settings["filesystem"]["denyRead"])
        self.assertEqual(settings["network"]["allowedDomains"], ["api.example.com"])


class GitCommonDirTest(SandboxCase):
    def test_project_and_non_repository(self):
        self.assertEqual(sandbox.git_common_dir(self.project),
                         (self.project / ".git").resolve())
        plain = self.root / "plain"
        plain.mkdir()
        self.assertIsNone(sandbox.git_common_dir(plain))

    def test_git_env_failure_is_ignored(self):
        with mock.patch.object(sandbox.gitutil, "git_env",
                               side_effect=RuntimeError("shadow failed")):
            self.assertIsNone(sandbox.git_common_dir(self.project))
            argv = self.bwrap()
        project = str(self.project.resolve())
        self.assertIn((project, project), self.pairs(argv, "--bind"))


if __name__ == "__main__":
    unittest.main()
