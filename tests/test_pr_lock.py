"""One `aaagent pr` / `aaagent branch-done` at a time.

Two runs must not both push the same branch and open a pull request: the second one is refused
with a clear message. A failed push must say that the branch is closed but not pushed.
"""

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import branching, session, tasks  # noqa: E402
from aaagent.config import Config, project_config_path, set_toml_value  # noqa: E402
from aaagent.tasks import FlowError  # noqa: E402

FAKE_GH = ROOT / "tests" / "fake_gh.py"


class RepoCase(unittest.TestCase):
    """A temp git project on `main`, a bare `origin`, and the fake gh."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.origin = Path(self.tmp.name) / "origin.git"
        self.gh_log = Path(self.tmp.name) / "gh.jsonl"
        self.env_backup = dict(os.environ)

        def restore():
            os.environ.clear()
            os.environ.update(self.env_backup)
        self.addCleanup(restore)
        os.environ.update({
            "AAAGENT_USER_CONFIG": str(Path(self.tmp.name) / "none.toml"),
            "AAAGENT_GH": str(FAKE_GH),
            "FAKE_GH_LOG": str(self.gh_log),
            "FAKE_GH_FAIL": "",
            "FAKE_GH_SLEEP": "",
            "AAAGENT_PROJECT": str(self.project),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        self.git("init", "-q", "-b", "main")
        (self.project / "README.md").write_text("hi\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], check=True)
        self.git("remote", "add", "origin", str(self.origin))
        session.init_project(self.project, Config.load(self.project))
        self.cfg = Config.load(self.project)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.project, check=True,
                              capture_output=True, text=True).stdout

    def write_mode(self, mode):
        set_toml_value(project_config_path(self.project), "git", "branch_mode", mode)
        self.cfg = Config.load(self.project)

    def calls(self, path: Path) -> list:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def make_branch(self, branch="feat/race", filename="race.txt", subject="feat: race"):
        """Switch to a new branch off `main` and commit one file; (base head, commit)."""
        base_head = self.git("rev-parse", "HEAD").strip()
        self.git("switch", "-q", "-c", branch)
        (self.project / filename).write_text("work\n")
        self.git("add", filename)
        self.git("commit", "-q", "-m", subject)
        commit = self.git("log", "-1", "--format=%h %s").strip()
        return base_head, commit

    def write_closed(self, branch, base, start_head, commit) -> Path:
        """A closed batch history file with no pull request yet."""
        record = {"branch": branch, "base": base, "start_head": start_head, "mode": "pr",
                  "tasks": ["001-race"], "commits": [commit], "closed": tasks.now(),
                  "pr_url": None, "pr_error": None}
        directory = branching.batches_dir(self.project)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"20260101-000000-{branch.replace('/', '_')}.json"
        path.write_text(json.dumps(record, indent=2) + "\n")
        return path


class PrLockTest(RepoCase):
    def test_the_lock_file_lives_in_the_agent_dir(self):
        self.assertEqual(branching.pr_lock_file(self.project),
                         tasks.agent_dir(self.project) / "pr.lock")

    def test_pr_lock_is_re_entrant_in_one_thread(self):
        with branching.pr_lock(self.project):
            with branching.pr_lock(self.project):
                pass
        self.assertTrue(branching.pr_lock_file(self.project).exists())

    def test_a_second_run_is_refused_and_pushes_nothing(self):
        base_head, commit = self.make_branch()
        path = self.write_closed("feat/race", "main", base_head, commit)
        self.git("switch", "-q", "main")

        lock_path = branching.pr_lock_file(self.project)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with self.assertRaisesRegex(FlowError, "already running"):
                    branching.retry_pr(self.project, self.cfg)
            finally:
                fcntl.flock(held.fileno(), fcntl.LOCK_UN)

        self.assertEqual(self.calls(self.gh_log), [], "the fake gh was not called")
        record = json.loads(path.read_text())
        self.assertIsNone(record["pr_url"], "the closed record was not opened")
        self.assertNotIn("feat/race", self.origin_branches(), "the branch was not pushed")

    def origin_branches(self) -> list[str]:
        out = subprocess.run(["git", "branch", "--list", "--format=%(refname:short)"],
                             cwd=self.origin, check=True, capture_output=True, text=True).stdout
        return [line.strip() for line in out.splitlines() if line.strip()]


class FailedPushTest(RepoCase):
    def test_a_failed_push_says_the_branch_is_closed_but_not_pushed(self):
        self.write_mode("pr")
        base_head, commit = self.make_branch("feat/push", "push.txt", "feat: push")
        batch_path = branching.batch_file(self.project)
        batch_path.parent.mkdir(parents=True, exist_ok=True)
        batch_path.write_text(json.dumps({
            "branch": "feat/push", "base": "main", "start_head": base_head, "mode": "pr",
            "started": tasks.now(), "tasks": ["001-push"],
        }, indent=2) + "\n")
        self.git("remote", "remove", "origin")

        lines = branching.finish(self.project, self.cfg, push=True)

        self.assertTrue(any("could not push feat/push to origin" in line for line in lines),
                        lines)
        self.assertIn(
            "the branch is closed but not pushed: its commits stay on feat/push, and new "
            "tasks start from main without them until it is pushed", lines)
        self.assertTrue(any("run `aaagent pr` to retry" in line for line in lines), lines)
        self.assertEqual(branching.last_closed(self.project)["pr_url"], None)
        self.assertEqual(self.git("branch", "--show-current").strip(), "main")


if __name__ == "__main__":
    unittest.main()
