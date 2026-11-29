"""Live activity records written by run_job while a job runs, and their cleanup."""

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
os.environ.setdefault("AAAGENT_POLL_SECONDS", "0.05")

from aaagent import worker  # noqa: E402
from aaagent.config import Config  # noqa: E402

# Emits a few events with a pause between them so the activity file can be read mid-job.
FAKE_OC = '''#!/usr/bin/env python3
import json, time
def emit(e):
    print(json.dumps(e), flush=True)
emit({"type": "step_start", "sessionID": "ses_fake1", "part": {"type": "step-start"}})
time.sleep(1.1)
emit({"type": "tool_use", "sessionID": "ses_fake1", "part": {"tool": "edit", "state": {"status": "completed", "input": {"path": "lib/foo.py"}}}})
time.sleep(1.1)
emit({"type": "text", "sessionID": "ses_fake1", "part": {"text": "I'll start by reading the plan"}})
emit({"type": "step_finish", "sessionID": "ses_fake1", "part": {"tokens": {"input": 12300, "output": 4100}}})
time.sleep(0.2)
'''

# Several events at once: with time patched, only the first and the one after a second are saved.
FAKE_MANY = '''#!/usr/bin/env python3
import json
for i in range(4):
    print(json.dumps({"type": "tool_use", "sessionID": "ses_fake1", "part": {"tool": "shell",
        "state": {"status": "completed", "input": {"command": "echo %d" % i}}}}), flush=True)
'''

# A normal Claude-style burst: text, then a command, then a long silent stretch.
FAKE_TRAILING = '''#!/usr/bin/env python3
import json, time
def emit(e):
    print(json.dumps(e), flush=True)
emit({"type": "text", "sessionID": "ses_fake1", "part": {"text": "starting the tests"}})
emit({"type": "tool_use", "sessionID": "ses_fake1", "part": {"tool": "shell", "state": {"status": "completed", "input": {"command": "pytest -q"}}}})
time.sleep(4)
'''


class ActivityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.project = Path(self.tmp.name) / "proj"
        self.project.mkdir()
        self.bin = Path(self.tmp.name) / "fake_opencode.py"
        self.env_backup = dict(os.environ)
        os.environ["AAAGENT_OPENCODE_BIN"] = str(self.bin)
        os.environ["AAAGENT_USER_CONFIG"] = str(Path(self.tmp.name) / "user.toml")
        self.cfg = Config({"workers": {}, "flow": {}, "reviewer": {"model": "planner"}})

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        self.tmp.cleanup()

    def fake(self, source):
        self.bin.write_text(source)
        self.bin.chmod(0o755)

    def job(self, **over):
        base = {"id": "job-1", "worker": "worker1", "task": "052-live-activity",
                "phase": "implement", "round": 1, "model": "opencode-go/test",
                "agent": "aaagent-worker", "prompt": "do it", "timeout": 20,
                "log": str(self.project / ".aaagent" / "logs" / "worker1.log")}
        base.update(over)
        return base

    # -- paths and reading ---------------------------------------------------

    def test_read_activity_returns_none_for_missing_or_broken_files(self):
        self.assertIsNone(worker.read_activity(self.project, "worker1", "job-1"))
        path = worker.activity_file(self.project, "worker1", "job-1")
        path.parent.mkdir(parents=True)
        path.write_text("{not json\n")
        self.assertIsNone(worker.read_activity(self.project, "worker1", "job-1"))
        worker.write_json(path, {"job": "job-1"})
        self.assertEqual(worker.read_activity(self.project, "worker1", "job-1"),
                         {"job": "job-1"})

    def test_activity_files_live_outside_the_queue_dir(self):
        path = worker.activity_file(self.project, "worker1", "job-1")
        self.assertEqual(path, self.project / ".aaagent" / "workers" / "activity"
                         / "worker1--job-1.json")
        queue = worker.queue_dir(self.project, "worker1")
        queue.mkdir(parents=True)
        (queue / "pending.json").write_text("{}\n")
        worker.write_json(path, {"job": "job-1"})
        self.assertEqual([p.name for p in worker.pending_jobs(self.project, "worker1")],
                         ["pending.json"])

    # -- the text of a last action -------------------------------------------

    def test_clean_strips_ansi_keeps_the_last_line_and_marks_says(self):
        self.assertEqual(worker.clean("\x1b[2m   shell  git status\x1b[0m"),
                         "shell git status")
        self.assertEqual(worker.clean("  edit  lib/a.py\n\x1b[2m  » I'll start by reading\x1b[0m\n  "),
                         "says: I'll start by reading")
        self.assertEqual(worker.clean("\x1b[31m  error: boom\x1b[0m"), "error: boom")
        self.assertEqual(worker.clean("   "), "")
        self.assertEqual(len(worker.clean("  shell  " + "x" * 300)), 160)

    # -- run_job writes an activity record and removes it --------------------

    def test_activity_file_exists_during_a_job_and_is_removed_after(self):
        self.fake(FAKE_OC)
        result = []
        thread = threading.Thread(target=lambda: result.append(
            worker.run_job(self.project, self.job(), self.cfg, out=io.StringIO())))
        thread.start()
        path = worker.activity_file(self.project, "worker1", "job-1")
        def steps():
            return (worker.read_activity(self.project, "worker1", "job-1") or {}).get("steps", 0)

        deadline = time.time() + 5
        while steps() < 1 and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(path.exists(), "the activity file should exist while the job runs")
        rec = worker.read_activity(self.project, "worker1", "job-1")
        self.assertEqual(rec["job"], "job-1")
        self.assertEqual(rec["worker"], "worker1")
        self.assertEqual(rec["task"], "052-live-activity")
        self.assertEqual(rec["phase"], "implement")
        self.assertEqual(rec["round"], 1)
        self.assertIn(rec["last_action"],
                      ("edit lib/foo.py", "says: I'll start by reading the plan"))
        self.assertGreaterEqual(rec["steps"], 1)
        self.assertEqual(set(rec["tokens"]), {"input", "output"})
        self.assertLessEqual(rec["last_event"], time.time())
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(path.exists(), "the activity file is removed when the job ends")
        self.assertEqual(result[0]["status"], "ok")

    def test_a_burst_is_flushed_even_when_the_stream_then_goes_quiet(self):
        self.fake(FAKE_TRAILING)
        result = []
        thread = threading.Thread(target=lambda: result.append(
            worker.run_job(self.project, self.job(), self.cfg, out=io.StringIO())))
        thread.start()
        path = worker.activity_file(self.project, "worker1", "job-1")
        deadline = time.time() + 4
        rec = None
        while time.time() < deadline:
            rec = worker.read_activity(self.project, "worker1", "job-1")
            if rec and rec.get("steps") == 2:
                break
            time.sleep(0.05)
        self.assertIsNotNone(rec, "the trailing flush must write while the job is still running")
        self.assertEqual(rec["steps"], 2)
        self.assertEqual(rec["last_action"], "shell pytest -q")
        self.assertTrue(thread.is_alive(), "the backend is still in its silent stretch")
        self.assertLess(time.time() - rec["last_event"], 2.0,
                        "last_event must be the time of the command, not the job start")
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(path.exists())
        time.sleep(1.2)
        self.assertFalse(path.exists(), "a cancelled flush must not recreate the record")

    def test_writes_are_throttled_to_once_a_second_but_the_first_is_immediate(self):
        self.fake(FAKE_MANY)
        times = iter([1000.0, 1000.0, 1000.4, 1000.5, 1001.1, 1002.0])
        with mock.patch.object(worker.time, "time", lambda: next(times, 1002.0)):
            with mock.patch.object(worker, "write_json") as write:
                result = worker.run_job(self.project, self.job(), self.cfg, out=io.StringIO())
        self.assertEqual(write.call_count, 2)
        self.assertEqual(result["status"], "ok")

    def test_activity_write_errors_do_not_break_the_job(self):
        self.fake(FAKE_MANY)
        with mock.patch.object(worker, "write_json", side_effect=OSError("read-only")):
            result = worker.run_job(self.project, self.job(), self.cfg, out=io.StringIO())
        self.assertEqual(result["status"], "ok")

    # -- daemon startup ------------------------------------------------------

    def test_serve_removes_this_workers_stale_activity_files(self):
        activity = worker.activity_dir(self.project)
        activity.mkdir(parents=True)
        stale = activity / "worker1--old.json"
        stale.write_text("{}\n")
        other = activity / "worker2--old.json"
        other.write_text("{}\n")
        self.assertEqual(worker.serve(self.project, "worker1", once=True), 0)
        self.assertFalse(stale.exists())
        self.assertTrue(other.exists(), "another worker's activity is left alone")


if __name__ == "__main__":
    unittest.main()
