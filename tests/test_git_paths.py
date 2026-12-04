"""Git path parsing: real names for quoted (non-ASCII, spaced, special) paths."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import branching, gitutil  # noqa: E402


class GitPathCase(unittest.TestCase):
    """A temp git repository with a plain initial commit."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.env_backup = dict(os.environ)
        self.addCleanup(self.restore_env)
        os.environ.update({
            "AAAGENT_USER_CONFIG": str(Path(self.tmp.name) / "none.toml"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.quotePath", "true")
        (self.project / "README.md").write_text("hi\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")

    def restore_env(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.project, check=True,
                              capture_output=True, text=True).stdout


class PathParsingTest(GitPathCase):
    def test_untracked_names_with_spaces_and_non_ascii(self):
        (self.project / "é.txt").write_text("hello\n")
        (self.project / "a b.txt").write_text("world\n")

        self.assertEqual(sorted(gitutil.dirty_paths(self.project)), ["a b.txt", "é.txt"])
        self.assertEqual(sorted(gitutil.untracked(self.project)), ["a b.txt", "é.txt"])

        diff = gitutil.full_diff(self.project, None)
        self.assertIn("é.txt", diff)
        self.assertIn("a b.txt", diff)
        self.assertIn("hello", diff)
        self.assertIn("world", diff)

    def test_a_staged_rename_keeps_the_new_name(self):
        (self.project / "old.txt").write_text("content\n")
        self.git("add", "old.txt")
        self.git("commit", "-q", "-m", "old")
        self.git("mv", "old.txt", "새.txt")

        self.assertEqual(gitutil.dirty_paths(self.project), ["새.txt"])

    def test_a_modified_tracked_non_ascii_file(self):
        (self.project / "café.txt").write_text("one\n")
        self.git("add", "café.txt")
        self.git("commit", "-q", "-m", "cafe")
        (self.project / "café.txt").write_text("two\n")

        self.assertEqual(gitutil.dirty_paths(self.project), ["café.txt"])
        self.assertEqual(gitutil.untracked(self.project), [])

    def test_commit_paths_excludes_a_preexisting_non_ascii_file(self):
        (self.project / "é.txt").write_text("before the task\n")
        (self.project / "task.txt").write_text("the task\n")

        gitutil.commit_paths(self.project, "feat: task", "", ["."], exclude=["é.txt"])

        changed = self.git("show", "--name-only", "--format=", "HEAD").split()
        self.assertIn("task.txt", changed)
        self.assertNotIn("é.txt", changed)
        self.assertEqual(gitutil.untracked(self.project), ["é.txt"])

    def test_branching_tracked_changes_use_the_real_name(self):
        (self.project / "naïve.txt").write_text("one\n")
        self.git("add", "naïve.txt")
        self.git("commit", "-q", "-m", "naive")
        (self.project / "naïve.txt").write_text("two\n")

        self.assertEqual(branching._tracked_changes(self.project), ["naïve.txt"])


if __name__ == "__main__":
    unittest.main()
