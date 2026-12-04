"""Concurrent task creation and state updates must not clash or lose changes."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from aaagent import session, tasks  # noqa: E402
from aaagent.config import Config  # noqa: E402


class ConcurrencyTest(unittest.TestCase):
    """A temporary git project with `.aaagent/`, no fakes needed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.env_backup = dict(os.environ)

        def restore():
            os.environ.clear()
            os.environ.update(self.env_backup)
        self.addCleanup(restore)
        os.environ.update({
            "AAAGENT_USER_CONFIG": str(Path(self.tmp.name) / "none.toml"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        })
        self.git("init", "-q")
        (self.project / "README.md").write_text("hi\n")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")
        session.init_project(self.project, Config.load(self.project))

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.project, check=True,
                              capture_output=True, text=True).stdout

    def run_threads(self, count, fn):
        """Run `fn(i)` in `count` threads at once, re-raising the first failure."""
        errors = []

        def work(i):
            try:
                fn(i)
            except BaseException as exc:  # noqa: BLE001 - report it in the main thread
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if errors:
            raise errors[0]

    def new_task(self, title="work") -> tasks.Task:
        return tasks.create(self.project, title)

    def temp_files(self, task: tasks.Task) -> list[Path]:
        return list(task.path.glob("*.tmp"))

    def test_concurrent_creates_get_unique_numbers(self):
        made = []

        def create(i):
            made.append(tasks.create(self.project, f"t{i}"))

        self.run_threads(8, create)

        self.assertEqual(len(made), 8)
        numbers = [int(task.id.split("-", 1)[0]) for task in made]
        self.assertEqual(len(set(numbers)), 8, numbers)
        folders = [p for p in tasks.tasks_dir(self.project).iterdir()
                   if p.is_dir() and re.match(r"\d+-", p.name)]
        self.assertEqual(len(folders), 8, folders)

    def test_concurrent_updates_do_not_lose_changes(self):
        task = self.new_task()

        self.run_threads(10, lambda i: task.update(**{f"k{i}": i}))

        state = task.load()
        for i in range(10):
            self.assertEqual(state.get(f"k{i}"), i, f"k{i} was lost")
        self.assertEqual(self.temp_files(task), [])

    def test_concurrent_log_events_do_not_lose_events(self):
        task = self.new_task()

        self.run_threads(10, lambda i: task.log_event(f"e{i}"))

        history = task.load().get("history", [])
        self.assertEqual(sorted(entry["event"] for entry in history),
                         [f"e{i}" for i in range(10)])
        self.assertEqual(self.temp_files(task), [])

    def test_no_temp_files_left_after_concurrent_writes(self):
        task = self.new_task()

        def write(i):
            task.update(**{f"k{i}": i})
            task.log_event(f"e{i}")

        self.run_threads(10, write)

        state = task.load()
        for i in range(10):
            self.assertEqual(state.get(f"k{i}"), i)
        self.assertEqual(sorted(entry["event"] for entry in state["history"]),
                         [f"e{i}" for i in range(10)])
        for task in tasks.all_tasks(self.project):
            self.assertEqual(self.temp_files(task), [], task.id)

    def test_edit_state_persists_changes(self):
        task = self.new_task()

        with task.edit_state() as state:
            state["custom"] = {"answer": 42}
            state["history"].append({"event": "edited"})

        state = task.load()
        self.assertEqual(state.get("custom"), {"answer": 42})
        self.assertEqual(state["history"][-1], {"event": "edited"})
        self.assertEqual(self.temp_files(task), [])

    def test_edit_state_discards_changes_when_the_body_raises(self):
        task = self.new_task()
        task.update(marker="before")

        with self.assertRaises(RuntimeError):
            with task.edit_state() as state:
                state["marker"] = "after"
                state["added"] = True
                raise RuntimeError("boom")

        state = task.load()
        self.assertEqual(state.get("marker"), "before")
        self.assertNotIn("added", state)
        self.assertEqual(self.temp_files(task), [])

    def test_concurrent_edit_state_does_not_lose_changes(self):
        task = self.new_task()

        def edit(i):
            with task.edit_state() as state:
                state[f"k{i}"] = i

        self.run_threads(10, edit)

        state = task.load()
        for i in range(10):
            self.assertEqual(state.get(f"k{i}"), i, f"k{i} was lost")
        self.assertEqual(self.temp_files(task), [])

    def test_update_on_a_removed_task_raises_and_does_not_recreate_it(self):
        task = self.new_task()
        shutil.rmtree(task.path)

        with self.assertRaises(OSError):
            task.update(status="abandoned")

        self.assertFalse(task.path.exists())


if __name__ == "__main__":
    unittest.main()
