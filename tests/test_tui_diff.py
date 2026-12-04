"""The dashboard's `d` view: the task's worktree changes, or its commit once committed."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import tasks, tui  # noqa: E402

PLAN = """---
task: {task_id}
worker:
files: a.txt
---
# Goal
Change a.txt.
"""


class TaskDiffTextTest(unittest.TestCase):
    """A temp git project and a task whose plan says it changes `a.txt`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.env_backup = dict(os.environ)
        self.addCleanup(self.restore_env)
        os.environ.update({
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        self.git("init", "-q")
        (self.project / "a.txt").write_text("base\n")
        self.git("add", "a.txt")
        self.git("commit", "-q", "-m", "init")
        self.task = tasks.create(self.project, "x")
        self.task.plan.write_text(PLAN.format(task_id=self.task.id))

    def restore_env(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.project, check=True,
                              capture_output=True, text=True).stdout

    def test_shared_tree_shows_the_working_tree_change(self):
        (self.project / "a.txt").write_text("changed\n")

        suffix, text = tui.task_diff_text(self.project, self.task)

        self.assertEqual(suffix, "changes since the task started")
        self.assertIn("+changed", text)

    def test_worktree_shows_the_worktree_change(self):
        worktree = Path(self.tmp.name) / "wt"
        self.git("worktree", "add", "-q", "-b", f"aaagent/{self.task.id}", str(worktree))
        (worktree / "a.txt").write_text("worktree change\n")
        (self.project / "a.txt").write_text("main change\n")
        self.task.update(worktree=str(worktree))

        suffix, text = tui.task_diff_text(self.project, self.task)

        self.assertEqual(suffix, "changes since the task started")
        self.assertIn("+worktree change", text)
        self.assertNotIn("main change", text, "the main tree's change is not the task's")

    def test_committed_shows_the_commit(self):
        (self.project / "a.txt").write_text("committed change\n")
        self.git("add", "a.txt")
        self.git("commit", "-q", "-m", "add the change")
        commit = self.git("rev-parse", "HEAD").strip()
        self.task.update(status="committed", commit=commit)

        suffix, text = tui.task_diff_text(self.project, self.task)

        self.assertEqual(suffix, f"commit {commit[:12]}")
        self.assertIn("add the change", text)
        self.assertIn("a.txt", text)


if __name__ == "__main__":
    unittest.main()
